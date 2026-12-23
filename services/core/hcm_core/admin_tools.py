"""init 컨테이너에서 도는 운영 도구. 비밀 값은 화면이나 로그에 출력하지 않는다.

  init            비밀 토큰 준비 + 자료 폴더 권한(매번 up 할 때 실행되며, 이미 있으면 바꾸지 않는다)
  restore         표준입력의 백업(tar.gz)으로 자료를 교체. 이전 자료는 before-restore-<시각>/ 에 남긴다
  reset           학습 자료·대화 삭제
"""
from __future__ import annotations

import os
import pathlib
import secrets
import shutil
import sqlite3
import sys
import tarfile
import time

DATA = pathlib.Path(os.environ.get("HCM_DATA", "/data"))  # 호스트의 ./data 전체
SECRETS = DATA / "secrets"
SOCKS = pathlib.Path("/socks")
DIRS = ("db", "blobs", "staging", "backups", "logs", "media-models")
UID, GID = int(os.environ.get("HCM_RUN_UID") or 10001), int(os.environ.get("HCM_RUN_GID") or 10001)
KEYS = {"admin": "HCM_ADMIN_TOKEN", "internal": "HCM_INTERNAL_TOKEN", "sandbox": "HCM_SANDBOX_TOKEN"}


def own(p, mode):
    if os.geteuid() == 0:
        os.chown(p, UID, GID)
    os.chmod(p, mode)


def init():
    try:
        prepare()
    except OSError as e:
        sys.exit(f"자료 폴더를 준비하지 못했습니다: {e.filename or DATA} ({e.strerror}). 호스트에서 sudo chown -R {UID}:{GID} data 를 실행한 뒤 다시 시도하세요. NFS 처럼 소유자를 바꿀 수 없는 곳이면 HCM_DATA_DIR 을 로컬 디스크로 바꾸세요")


def prepare():
    for name, var in KEYS.items():
        d, f = SECRETS / name, SECRETS / name / "token"
        d.mkdir(parents=True, exist_ok=True)
        want, have = os.environ.get(var, "").strip(), f.read_text().strip() if f.exists() else ""
        if want and name == "admin" and len(want) < 24:
            sys.exit("HCM_ADMIN_TOKEN 은 24자 이상이어야 합니다")
        if want and want != have:
            what = ".env 값을 사용"
        elif have:
            want, what = have, "기존 값 유지"
        else:
            want, what = secrets.token_hex(32), "새로 만듦"
        if want != have:
            t = d / ".token.new"
            t.write_text(want + "\n")
            own(t, 0o600)
            os.replace(t, f)
        own(f, 0o600)
        own(d, 0o700)
        print(f"{name} 토큰: {what}")
    k = SECRETS / "master" / "key"  # 공급자 키 암호화용. 잃어버리면 등록한 키를 다시 입력해야 한다
    k.parent.mkdir(exist_ok=True)
    if not k.exists():
        k.write_text(secrets.token_hex(32) + "\n")
        print("master 키: 새로 만듦")
    own(k, 0o600)
    own(k.parent, 0o700)
    for n in DIRS:  # HCM_UID 를 바꿨을 때만 전체 소유자를 고친다
        (DATA / n).mkdir(exist_ok=True)
        if (DATA / n).stat().st_uid != UID:
            own_tree(DATA / n)
        own(DATA / n, 0o700)
    for n in f"{os.environ.get('HCM_LOG_SERVICES', '')} {os.environ.get('HCM_LOG_SERVICES_ADDED', '')}".split():
        (DATA / "logs" / n).mkdir(exist_ok=True)  # 여기서 만들지 않으면 Docker 가 나중에 root 소유로 만든다
    own_tree(DATA / "logs")
    own(SECRETS, 0o700)
    own(DATA, 0o755)
    for d in SOCKS.glob("*"):
        own_tree(d)
        own(d, 0o700)


def own_tree(p):
    if os.geteuid() == 0:
        for d, ds, fs in os.walk(p, topdown=False):  # 맨 위 폴더를 마지막에 바꿔, 중간에 끊겨도 다음에 다시 한다
            for x in [*(os.path.join(d, f) for f in fs), d]:
                os.chown(x, UID, GID, follow_symlinks=False)


def restore():
    tmp = DATA / f".restore-{os.getpid()}"
    tmp.mkdir(mode=0o700)
    try:
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as t:
            for m in t:
                if m.name.split("/")[0] in ("db", "blobs"):
                    t.extract(m, tmp, filter="data")  # 절대 경로·상위 경로·장치 파일을 거부한다
        db = tmp / "db" / "hcm.sqlite3"
        if not db.is_file():
            sys.exit("HCM 백업 파일이 아닙니다")
        c = sqlite3.connect(db)
        ok = c.execute("PRAGMA integrity_check").fetchone()[0]
        miss = [s for (s,) in c.execute("SELECT DISTINCT sha256 FROM blob_refs") if not (tmp / "blobs" / s[:2] / s).is_file()]
        c.close()
        if ok != "ok" or miss:
            sys.exit(f"백업이 손상됐습니다(무결성 {ok}, 없는 파일 {len(miss)}개). 현재 자료는 그대로입니다")
        (tmp / "blobs").mkdir(exist_ok=True)
        old = DATA / f"before-restore-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
        old.mkdir(mode=0o700)
        for n in ("db", "blobs"):
            if (DATA / n).exists():
                os.rename(DATA / n, old / n)
            os.rename(tmp / n, DATA / n)
        prepare()
        print(f"무결성 확인 후 복원했습니다. 이전 자료: {old.name}/")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def reset():
    for p in [DATA / n for n in ("db", "blobs", "staging", "backups", "logs")] + list(DATA.glob("before-restore-*")):
        shutil.rmtree(p, ignore_errors=True)
    print("지웠습니다")


if __name__ == "__main__":
    {"init": init, "restore": restore, "reset": reset}[sys.argv[1]]()
