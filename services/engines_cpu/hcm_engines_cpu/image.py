"""이미지 분석: 크기·색 히스토그램·윤곽/도형 검출·간단 계수. 학습된 신경망은 쓰지 않는다."""
from __future__ import annotations

import cv2
import numpy as np

from hcm_common.errors import HcmError

COLORS = {"red": (220, 40, 40), "green": (40, 170, 60), "blue": (40, 70, 220), "yellow": (235, 210, 40), "black": (20, 20, 20), "white": (245, 245, 245), "purple": (150, 50, 180), "orange": (240, 140, 30)}
MAX_PIXELS = 40_000_000


def decode(data: bytes):
    head = np.frombuffer(data, np.uint8)
    try:
        im = cv2.imdecode(head, cv2.IMREAD_COLOR)
    except cv2.error:
        im = None
    if im is None:
        raise HcmError("bad_image", "이미지로 해석할 수 없는 파일입니다", 422)
    if im.shape[0] * im.shape[1] > MAX_PIXELS:
        raise HcmError("too_large", "이미지 화소 수가 너무 많습니다", 413)
    return im


def color_name(bgr):
    lab = lambda c: cv2.cvtColor(np.uint8([[c]]), cv2.COLOR_BGR2LAB)[0][0].astype(int)
    v = lab(bgr)
    return min(COLORS, key=lambda k: int(((lab(COLORS[k][::-1]) - v) ** 2).sum()))


def shape_name(cnt):
    area, per = cv2.contourArea(cnt), cv2.arcLength(cnt, True)
    ap = cv2.approxPolyDP(cnt, 0.035 * per, True)
    circ = 4 * np.pi * area / (per * per) if per else 0
    if len(ap) == 3:
        return "triangle"
    if len(ap) == 4:
        (_, (w, h), _) = cv2.minAreaRect(cnt)
        return "square" if 0.9 <= min(w, h) / max(w, h, 1) else "rectangle"
    if len(ap) >= 6 and circ > 0.8:
        return "circle"
    return "polygon"


def analyze(data: bytes, min_area=0.0004) -> dict:
    im = decode(data)
    h, w = im.shape[:2]
    # 배경: 가장자리 화소의 중앙값. 배경과의 색 거리로 전경을 나눈다
    edge = np.concatenate([im[0], im[-1], im[:, 0], im[:, -1]])
    bg = np.median(edge, axis=0)
    dist = np.linalg.norm(im.astype(np.float32) - bg, axis=2)
    mask = (dist > 40).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    cnts = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]
    obj = []
    for c in cnts:
        a = cv2.contourArea(c)
        if a < min_area * w * h:
            continue
        x, y, bw, bh = (int(v) for v in cv2.boundingRect(c))
        m = np.zeros((h, w), np.uint8)
        cv2.drawContours(m, [c], -1, 255, -1)
        inner = cv2.erode(m, np.ones((3, 3), np.uint8))
        bgr = cv2.mean(im, inner if inner.any() else m)[:3]
        obj.append({"shape": shape_name(c), "color": color_name(bgr), "bbox": [x, y, bw, bh], "area": float(a)})
    obj.sort(key=lambda o: (o["bbox"][1], o["bbox"][0]))
    hist = {c: [int(v) for v in cv2.calcHist([im], [i], None, [8], [0, 256]).ravel()] for i, c in enumerate(("blue", "green", "red"))}
    gray = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
    return {"width": w, "height": h, "channels": im.shape[2], "background": color_name(bg), "mean_rgb": [round(float(v), 1) for v in cv2.mean(im)[:3]][::-1], "sharpness": round(float(cv2.Laplacian(gray, cv2.CV_64F).var()), 2),
            "histogram_bins": hist, "objects": obj, "count": len(obj), "method": "OpenCV 윤곽선(배경이 고른 이미지에 맞음)"}


# ---- 평가용 합성 도형

def synth(rng):
    """(PNG 바이트, 정답). 도형은 겹치지 않는다."""
    w, h = 320, 240
    names = list(COLORS)
    bgc = rng.choice(["white", "black"])
    im = np.full((h, w, 3), COLORS[bgc][::-1], np.uint8)
    cells = [(x, y) for x in range(4) for y in range(3)]
    rng.shuffle(cells)
    truth = []
    for cx, cy in cells[:rng.randint(1, 7)]:
        col = rng.choice([c for c in names if c != bgc])
        s = rng.randint(24, 60)
        x, y = cx * 80 + rng.randint(4, 76 - s), cy * 80 + rng.randint(4, 76 - s)
        k = rng.choice(["circle", "square", "rectangle", "triangle"])
        c = COLORS[col][::-1]
        if k == "circle":
            r = s // 2
            cv2.circle(im, (x + r, y + r), r, c, -1)
            box = [x, y, 2 * r + 1, 2 * r + 1]
        elif k == "square":
            cv2.rectangle(im, (x, y), (x + s, y + s), c, -1)
            box = [x, y, s + 1, s + 1]
        elif k == "rectangle":
            t = max(10, s // 2)
            cv2.rectangle(im, (x, y), (x + s, y + t), c, -1)
            box = [x, y, s + 1, t + 1]
        else:
            cv2.fillPoly(im, [np.array([[x + s // 2, y], [x, y + s], [x + s, y + s]])], c)
            box = [x, y, s + 1, s + 1]
        truth.append({"shape": k, "color": col, "bbox": box})
    return cv2.imencode(".png", im)[1].tobytes(), truth


def iou(a, b):
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    i = max(0, x2 - x1) * max(0, y2 - y1)
    u = a[2] * a[3] + b[2] * b[3] - i
    return i / u if u else 0.0


def score(pred: list[dict], truth: list[dict], thr=0.5) -> dict:
    """bbox IoU 로 짝짓고 모양·색까지 맞아야 정답으로 센다."""
    left, tp, ious = list(pred), 0, []
    for t in truth:
        best = max(left, key=lambda p: iou(p["bbox"], t["bbox"]), default=None)
        if best and iou(best["bbox"], t["bbox"]) >= thr:
            ious.append(iou(best["bbox"], t["bbox"]))
            left.remove(best)
            tp += best["shape"] == t["shape"] and best["color"] == t["color"]
    p, r = tp / len(pred) if pred else 0.0, tp / len(truth) if truth else 0.0
    return {"f1": round(2 * p * r / (p + r), 4) if p + r else 0.0, "mean_iou": round(sum(ious) / len(ious), 4) if ious else 0.0, "count_ok": len(pred) == len(truth)}
