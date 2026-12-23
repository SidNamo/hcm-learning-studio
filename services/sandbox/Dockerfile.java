ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG JAVA_IMAGE=eclipse-temurin:21-jdk
FROM ${JAVA_IMAGE} AS lang
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app HOME=/tmp
WORKDIR /app
COPY services/sandbox/requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock && rm /tmp/requirements.lock
COPY services/common/hcm_common /app/hcm_common
COPY services/sandbox/hcm_sandbox /app/hcm_sandbox
COPY --from=lang /opt/java/openjdk /opt/java
RUN ln -s /opt/java/bin/java /opt/java/bin/javac /usr/local/bin/
RUN mkdir -p /run/sock && chmod 1777 /run/sock
USER 10001:10001
HEALTHCHECK --interval=15s --timeout=5s --start-period=40s --retries=5 CMD ["python", "-m", "hcm_common.healthcheck", "unix:///run/sock/sandbox.sock"]
CMD ["uvicorn", "hcm_sandbox.app:app", "--uds", "/run/sock/sandbox.sock", "--log-level", "warning"]
