ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app HOME=/tmp
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY services/engines_cpu/requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock && rm /tmp/requirements.lock
COPY services/common/hcm_common /app/hcm_common
COPY services/engines_cpu/hcm_engines_cpu /app/hcm_engines_cpu
USER 10001:10001
HEALTHCHECK --interval=15s --timeout=5s --start-period=40s --retries=5 CMD ["python", "-m", "hcm_common.healthcheck"]
CMD ["uvicorn", "hcm_engines_cpu.app:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "warning"]
