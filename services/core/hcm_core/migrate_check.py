"""DB 마이그레이션을 복사본에서만 시험하고 결과를 보여 준다. 원본은 바꾸지 않는다."""
import json
import os
import sqlite3
import sys
import tempfile
import threading

from hcm_common.util import Clock

from .db import DB, MIGRATIONS


def main(path):
    if not os.path.exists(path):
        return {"ok": True, "note": "아직 DB 가 없습니다(새 설치)"}
    with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as t:
        p = os.path.join(t, "copy.sqlite3")
        a, b = sqlite3.connect(f"file:{path}?mode=ro", uri=True), sqlite3.connect(p)
        a.backup(b)
        a.close()
        b.close()
        d = DB.__new__(DB)
        d.path, d.clock, d.migrations, d.local, d.wlock, d.conns, d.clock_lock = p, Clock(), MIGRATIONS, threading.local(), threading.RLock(), [], threading.Lock()
        try:
            return d.migrate(dry_run=True)
        finally:
            d.close()


if __name__ == "__main__":
    r = main(os.path.join(os.environ.get("HCM_DATA", "/data"), "db", "hcm.sqlite3"))
    print(json.dumps(r, ensure_ascii=False, indent=1))
    sys.exit(0 if r["ok"] else 1)
