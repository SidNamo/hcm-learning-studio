ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE}
ENV HCM_URL=http://127.0.0.1:8000 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app HOME=/tmp
WORKDIR /app
COPY services/core/requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock && rm /tmp/requirements.lock
COPY services/common/hcm_common /app/hcm_common
COPY services/core/hcm_core /app/hcm_core
COPY modules /app/modules
COPY scripts/hcm /usr/local/bin/hcm
COPY scripts/hcm_mcp_stdio.py /usr/local/bin/hcm-mcp-stdio
RUN chmod 755 /usr/local/bin/hcm /usr/local/bin/hcm-mcp-stdio && mkdir -p /data /run/hcm-sandbox /run/hcm-sandbox-node /run/hcm-sandbox-java /run/hcm-sandbox-csharp && chown 10001:10001 /data && chmod 1777 /run/hcm-sandbox*
USER 10001:10001
HEALTHCHECK --interval=15s --timeout=5s --start-period=40s --retries=5 CMD ["python", "-m", "hcm_common.healthcheck"]
CMD ["python", "-m", "hcm_core.main"]
