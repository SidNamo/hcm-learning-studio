"""서비스 로그를 ./data/logs/<서비스>/service.log 에도 남긴다."""
from __future__ import annotations

import logging
import logging.handlers
import os


def file_log(filters=()):
    """HCM_LOG_DIR 이 있으면 표준출력에 더해 파일로도 남긴다(10MB × 5개). 쓸 수 없으면 파일 없이 계속한다."""
    d, root = os.environ.get("HCM_LOG_DIR"), logging.getLogger()
    if not d or any(isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers):
        return
    try:
        h = logging.handlers.RotatingFileHandler(os.path.join(d, "service.log"), maxBytes=10_000_000, backupCount=5, encoding="utf-8")
    except OSError as e:
        logging.getLogger("hcm").warning("로그 파일을 쓸 수 없습니다: %s", e)
        return
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    for f in filters:
        h.addFilter(f)
    if not root.handlers:  # uvicorn 으로 띄운 서비스는 화면 출력이 사라지지 않게 함께 둔다
        root.addHandler(logging.StreamHandler())
    root.addHandler(h)
    if not logging.getLogger("uvicorn").propagate:
        logging.getLogger("uvicorn").addHandler(h)
