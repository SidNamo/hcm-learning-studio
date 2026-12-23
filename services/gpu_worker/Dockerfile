# NVIDIA 드라이버와 nvidia-container-toolkit 이 있는 호스트에서만 쓴다. CUDA 런타임 라이브러리는 CuPy 추가 패키지로 받는다.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app HOME=/tmp
WORKDIR /app
COPY services/gpu_worker/requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock && rm /tmp/requirements.lock
COPY services/common/hcm_common /app/hcm_common
COPY services/gpu_worker/hcm_gpu_worker /app/hcm_gpu_worker
USER 10001:10001
HEALTHCHECK --interval=15s --timeout=5s --start-period=40s --retries=5 CMD ["python", "-m", "hcm_common.healthcheck"]
CMD ["uvicorn", "hcm_gpu_worker.app:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "warning"]
