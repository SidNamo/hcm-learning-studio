"""공통 오류. 모든 서비스가 같은 JSON 형식 {"error": {code, message, details}} 을 쓴다."""
from __future__ import annotations


class HcmError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, **details):
        super().__init__(message)
        self.code, self.message, self.status, self.details = code, message, status, details

    def to_dict(self):
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


class LimitExceeded(HcmError):
    """추론·실행 제한 초과. 호출자는 abstain 으로 바꾼다."""

    def __init__(self, reason: str, message: str | None = None, **details):
        super().__init__(reason, message or f"제한 초과: {reason}", 422, **details)


class Unsupported(HcmError):
    def __init__(self, message: str, code: str = "unsupported", **details):
        super().__init__(code, message, 422, **details)
