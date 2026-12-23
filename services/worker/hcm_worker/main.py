from __future__ import annotations

import logging
import os
import signal
import socket
import threading

from hcm_common.errors import HcmError
from hcm_common.logs import file_log
from hcm_common.util import new_id

from .pipeline import Api, Cycle

log = logging.getLogger("hcm.worker")


def token():
    p = os.environ.get("HCM_INTERNAL_TOKEN_FILE")
    return open(p).read().strip() if p and os.path.exists(p) else os.environ["HCM_INTERNAL_TOKEN"]


def loop(api: Api, stop: threading.Event, idle=1.0):
    down = False
    while not stop.is_set():
        try:
            r = api.post("/internal/lease", {"owner": api.owner, "modules": True})
            down = False
        except HcmError as e:
            if not down:
                log.warning("Core 를 기다립니다: %s", e.message)
            down = True
            stop.wait(2)
            continue
        if not r["job"]:
            stop.wait(idle)
            continue
        j = r["job"]
        log.info("작업 시작 %s (%s)", j["id"], j["specialist_id"])
        hb = threading.Event()

        def beat():
            while not hb.wait(15):
                try:
                    api.job(j["id"], "heartbeat")
                except HcmError:
                    return
        threading.Thread(target=beat, daemon=True).start()
        try:
            Cycle(api, j, r["modules"]).run()
        except Exception:
            log.exception("작업 오류 %s", j["id"])
            try:
                api.job(j["id"], "release", status="failed", error="worker 내부 오류")
            except HcmError:
                pass
        finally:
            hb.set()


def run():
    logging.basicConfig(level=os.environ.get("HCM_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    file_log()
    logging.getLogger("httpx").setLevel("WARNING")
    stop = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stop.set())
    loop(Api(os.environ.get("HCM_CORE_URL", "http://core:8000"), token(), f"{socket.gethostname()}-{new_id('w')}"), stop)


if __name__ == "__main__":
    run()
