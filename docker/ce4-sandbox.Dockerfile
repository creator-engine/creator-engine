# Pre-baked offline CE4 sandbox OCI image (zero network fetch during test runs)
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir pytest==9.2.0 PyYAML==6.0.3 jsonschema==4.26.0 \
    && useradd -m -u 10001 -s /usr/sbin/nologin ce4sandbox

USER 10001:10001
WORKDIR /workspace
