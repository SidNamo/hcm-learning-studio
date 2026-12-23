"""SQLite 접근. Core 프로세스만 쓰며, 쓰기는 잠금 하나로 직렬화한다."""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import sqlite3
import threading
from contextlib import contextmanager

from hcm_common.errors import HcmError
from hcm_common.util import Clock

MIGRATIONS = pathlib.Path(__file__).parent / "migrations"


class DB:
    def __init__(self, path: str, clock: Clock | None = None, migrations=MIGRATIONS):
        self.path, self.clock, self.migrations = str(path), clock or Clock(), pathlib.Path(migrations)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.local, self.wlock = threading.local(), threading.RLock()
        self.conns, self.clock_lock = [], threading.Lock()
        self.migrate()

    def conn(self) -> sqlite3.Connection:
        c = getattr(self.local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            for p in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON", "busy_timeout=30000", "temp_store=MEMORY"):
                c.execute("PRAGMA " + p)
            self.local.c, self.local.depth = c, 0
            with self.clock_lock:
                self.conns.append(c)
        return c

    @contextmanager
    def tx(self):
        """쓰기 거래. 중첩하면 바깥 거래에 합쳐진다."""
        c = self.conn()
        with self.wlock:
            if self.local.depth:
                self.local.depth += 1
                try:
                    yield c
                finally:
                    self.local.depth -= 1
                return
            c.execute("BEGIN IMMEDIATE")
            self.local.depth = 1
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            else:
                c.execute("COMMIT")
            finally:
                self.local.depth = 0

    @contextmanager
    def read(self):
        """여러 조회를 같은 시점으로 묶는다."""
        c = self.conn()
        if self.local.depth or c.in_transaction:
            yield c
            return
        c.execute("BEGIN")
        try:
            yield c
        finally:
            c.execute("COMMIT")

    def q(self, sql, *a) -> list[dict]:
        return [dict(r) for r in self.conn().execute(sql, a)]

    def one(self, sql, *a) -> dict | None:
        r = self.conn().execute(sql, a).fetchone()
        return dict(r) if r else None

    def val(self, sql, *a):
        r = self.conn().execute(sql, a).fetchone()
        return r[0] if r else None

    def run(self, sql, *a) -> int:
        with self.tx() as c:
            return c.execute(sql, a).rowcount

    def insert(self, table, **kw):
        cols = ",".join(kw)
        with self.tx() as c:
            return c.execute(f"INSERT INTO {table}({cols}) VALUES({','.join('?' * len(kw))})", [self.enc(v) for v in kw.values()]).lastrowid

    def update(self, table, where: dict, **kw) -> int:
        with self.tx() as c:
            return c.execute(f"UPDATE {table} SET {','.join(k + '=?' for k in kw)} WHERE {' AND '.join(k + '=?' for k in where)}",
                             [self.enc(v) for v in kw.values()] + list(where.values())).rowcount

    @staticmethod
    def enc(v):
        return json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v

    # ---- 마이그레이션
    def files(self):
        return sorted((int(re.match(r"(\d+)", p.name)[1]), p) for p in self.migrations.glob("[0-9]*.sql"))

    def version(self) -> int:
        c = self.conn()
        c.execute("CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
        return c.execute("SELECT COALESCE(MAX(version),0) FROM schema_version").fetchone()[0]

    def migrate(self, dry_run=False) -> dict:
        """번호순 적용. 적용 전 백업을 만들고, 실패하면 그 단계를 되돌린다. dry_run 은 복사본에서만 시험한다."""
        cur = self.version()
        todo = [(n, p) for n, p in self.files() if n > cur]
        known = max([n for n, _ in self.files()], default=0)
        if cur > known:
            raise HcmError("schema_too_new", f"DB 스키마 {cur} 는 이 프로그램({known})보다 새 버전입니다. 데이터는 바꾸지 않았습니다", 500)
        if dry_run:
            tmp = self.path + ".dryrun"
            self.backup(tmp)
            try:
                c = sqlite3.connect(tmp, isolation_level=None)
                for n, p in todo:
                    self._apply(c, n, p)
                ok = c.execute("PRAGMA integrity_check").fetchone()[0]
                c.close()
                return {"from": cur, "to": known, "steps": [p.name for _, p in todo], "ok": ok == "ok"}
            except sqlite3.Error as e:
                return {"from": cur, "to": known, "steps": [p.name for _, p in todo], "ok": False, "error": str(e)}
            finally:
                for s in ("", "-wal", "-shm"):
                    if os.path.exists(tmp + s):
                        os.remove(tmp + s)
        if todo and cur:
            self.backup(f"{self.path}.pre-v{todo[-1][0]}.bak")
        for n, p in todo:
            try:
                self._apply(self.conn(), n, p)
            except sqlite3.Error as e:
                raise HcmError("migration_failed", f"{p.name} 적용 실패, 이전 상태로 되돌렸습니다: {e}", 500)
        return {"from": cur, "to": known, "steps": [p.name for _, p in todo], "ok": True}

    def _apply(self, c, n, p):
        try:
            c.executescript("BEGIN IMMEDIATE;\n" + p.read_text() + f"\nINSERT INTO schema_version VALUES({n}, '{self.clock.iso()}');\nCOMMIT;")
        except sqlite3.Error:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise

    def backup(self, dest: str):
        """실행 중에도 일관된 사본(SQLite 온라인 백업)을 만든다."""
        src = sqlite3.connect(self.path)
        tmp = dest + ".tmp"
        d = sqlite3.connect(tmp)
        try:
            src.backup(d)
            d.execute("PRAGMA journal_mode=DELETE")
        finally:
            d.close()
            src.close()
        os.replace(tmp, dest)

    def close(self):
        with self.clock_lock:
            for c in self.conns:
                try:
                    c.close()
                except sqlite3.Error:
                    pass
            self.conns.clear()
        self.local = threading.local()


def free_bytes(path) -> int:
    return shutil.disk_usage(path).free
