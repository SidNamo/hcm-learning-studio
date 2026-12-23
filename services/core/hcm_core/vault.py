"""공급자 키 암호화. 마스터 키는 파일로만 있고 DB 에는 암호문만 들어간다."""
from __future__ import annotations

import base64
import os
import pathlib
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from hcm_common.errors import HcmError


class Vault:
    def __init__(self, path):
        self.path = pathlib.Path(path)

    def key(self) -> bytes:
        try:
            if not self.path.exists():
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(secrets.token_hex(32) + "\n")
            k = bytes.fromhex(self.path.read_text().strip())
        except FileExistsError:
            return self.key()
        except (OSError, ValueError):
            raise HcmError("no_master_key", "키를 암호화할 마스터 키(data/secrets/master/key)를 읽을 수 없습니다. docker compose logs init 을 확인하세요", 503)
        if len(k) != 32:
            raise HcmError("no_master_key", "마스터 키 파일이 손상됐습니다", 503)
        return k

    @staticmethod
    def aad(pid, field):
        return f"hcm-provider\0{pid}\0{field}".encode()

    def seal(self, pid, field, text: str) -> str:
        n = secrets.token_bytes(12)
        return "v1:" + base64.b64encode(n + AESGCM(self.key()).encrypt(n, text.encode(), self.aad(pid, field))).decode()

    def open(self, pid, field, blob: str) -> str:
        try:
            raw = base64.b64decode(blob.removeprefix("v1:"))
            return AESGCM(self.key()).decrypt(raw[:12], raw[12:], self.aad(pid, field)).decode()
        except (InvalidTag, ValueError):
            raise HcmError("key_unreadable", "저장된 키를 풀 수 없습니다(다른 서버의 백업이거나 마스터 키가 바뀜). 키를 다시 입력하세요", 409)
