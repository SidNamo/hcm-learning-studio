"""설정: config/hcm.yaml 기본값 < DB 에 저장한 값. 비밀은 환경변수·파일에서만 읽는다."""
from __future__ import annotations

import copy
import ipaddress
import json
import logging
import os
import pathlib

import yaml

from hcm_common.errors import HcmError

log = logging.getLogger("hcm.config")

# 웹·API 로 바꿀 수 있는 값과 허용 범위
RULES = {
    "learning.enabled": bool, "learning.mode": ("continuous", "interval", "idle", "manual"), "learning.interval_minutes": (1, 10080), "learning.idle_after_seconds": (10, 86400),
    "learning.workers": (1, 8), "learning.chat_priority": bool, "learning.min_cycle_gap_seconds": (0, 3600), "learning.cooldown_after_failures": (1, 100), "learning.cooldown_seconds": (0, 604800),
    "learning.exploration_every": (2, 1000), "learning.eval_samples": (5, 500), "learning.reevaluate_hours": (1, 8760), "learning.regression_drop": (0.0, 1.0),
    **{f"learning.priority.{k}": (0.0, 1.0) for k in "GUFNCD"},
    "retry.first_503_immediate": bool, "retry.subsequent_503_seconds": (0.1, 600), "retry.respect_retry_after": bool, "retry.chat_retry_budget_seconds": (0, 600), "retry.background_session_seconds": (0, 600),
    "retry.circuit_open_after": (1, 10000), "retry.circuit_cooldown_seconds": (1, 86400),
    "budget.rpm": (1, 10000), "budget.daily_requests": (0, 10 ** 7), "budget.daily_tokens": (0, 10 ** 10), "budget.concurrency": (1, 64), "budget.chat_reserved": (0, 63),
    "inference.max_depth": (1, 64), "inference.max_rows": (10, 100000), "inference.max_seconds": (0.05, 30.0),
    "storage.model_quota_bytes": (1024, 10 ** 13), "storage.global_quota_bytes": (1024, 10 ** 14), "storage.warn_ratio": (0.1, 1.0), "storage.checkpoint_retention": (1, 1000), "storage.snapshot_every_commits": (1, 100000),
    "storage.snapshot_every_seconds": (10, 10 ** 7), "storage.journal_days": (1, 3650), "storage.metrics_raw_days": (1, 365), "storage.metrics_days": (1, 3650), "storage.min_free_bytes": (0, 10 ** 13),
    "limits.image_bytes": (1024, 2 ** 31), "limits.audio_bytes": (1024, 2 ** 31), "limits.video_bytes": (1024, 2 ** 31), "limits.requests_per_minute": (1, 10 ** 6),
    "llm.manual_fallback": bool, "llm.health_probe_daily": bool, "compute.device": ("auto", "cpu", "gpu", "hybrid"), "compute.benchmark_on_startup": bool, "server.display_tz": str,
    "research.enabled": bool, "collab.max_nodes": (1, 50), "collab.max_depth": (1, 20), "collab.max_llm_calls": (0, 100), "collab.max_seconds": (1, 3600), "collab.max_tokens": (0, 10 ** 7),
}


class Config:
    def __init__(self, path=None, env=None):
        self.env = dict(os.environ if env is None else env)
        p = pathlib.Path(path or self.env.get("HCM_CONFIG", "/app/config/hcm.yaml"))
        self.dir = p.parent
        self.base = yaml.safe_load(p.read_text())
        if tz := self.env.get("HCM_DISPLAY_TZ"):
            self.base["server"]["display_tz"] = tz
        self.over: dict = {}

    def load(self, db):
        self.over = {r["key"]: json.loads(r["value"]) for r in db.q("SELECT key,value FROM settings WHERE key NOT LIKE '#%'")}

    def __call__(self, key):
        if key in self.over:
            return self.over[key]
        v = self.base
        for k in key.split("."):
            v = v[k]
        if isinstance(v, dict):
            v = copy.deepcopy(v)
            for k, x in self.over.items():
                if k.startswith(key + "."):
                    d, ks = v, k[len(key) + 1:].split(".")
                    for y in ks[:-1]:
                        d = d[y]
                    d[ks[-1]] = x
        return v

    def all(self):
        return {k: self(k) for k in self.base}

    def set(self, db, key, value, actor):
        r = RULES.get(key)
        if r is None:
            raise HcmError("unknown_setting", f"바꿀 수 없는 설정입니다: {key}")
        ok = isinstance(value, bool) if r is bool else isinstance(value, str) and 0 < len(value) < 64 if r is str else value in r if isinstance(r[0], str) else (
            isinstance(value, (int, float)) and not isinstance(value, bool) and r[0] <= value <= r[1])
        if not ok:
            raise HcmError("bad_setting", f"{key}: 허용 범위를 벗어난 값입니다 ({r if not isinstance(r, type) else r.__name__})")
        if key == "server.display_tz":
            import zoneinfo
            try:
                zoneinfo.ZoneInfo(value)
            except Exception:
                raise HcmError("bad_setting", "알 수 없는 시간대입니다")
        db.run("INSERT INTO settings VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
               key, json.dumps(value), db.clock.iso(), actor)
        self.over[key] = value


def check_bind(env: dict):
    """인증은 끌 수 없다. TLS 없이 외부 주소에 여는 것은 막지 않고 경고만 남긴다(23 C17: VPN 전제)."""
    if env.get("HCM_AUTH_DISABLED", "false").lower() == "true":
        raise SystemExit("HCM_AUTH_DISABLED 는 지원하지 않습니다. 인증은 끌 수 없습니다")
    if len(env.get("HCM_ADMIN_TOKEN", "")) < 24:
        raise SystemExit("HCM_ADMIN_TOKEN 이 없거나 24자보다 짧습니다. docker compose up -d 를 다시 실행하면 init 서비스가 만듭니다")
    bind = env.get("HCM_BIND") or "0.0.0.0"
    try:
        loop = ipaddress.ip_address(bind).is_loopback
    except ValueError:
        loop = bind == "localhost"
    tls = env.get("HCM_TLS_CERT") and env.get("HCM_TLS_KEY") or env.get("HCM_TLS_TERMINATED_UPSTREAM", "").lower() == "true"
    if not loop and not tls:
        log.warning("TLS 없이 외부 주소로 열림(HCM_BIND=%s, VPN 등 신뢰 네트워크 전제). 토큰과 내용이 평문으로 전송됩니다", bind)
