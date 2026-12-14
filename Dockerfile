# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Mykhailo Zvir
# One image for the API/console and the worker; compose.yaml picks the command.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PORT=8165 FORWARDED_ALLOW_IPS=127.0.0.1 HOME=/tmp CODEBRIEF_DEMO_DIR=/tmp
WORKDIR /app
COPY requirements.lock pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir -c requirements.lock ".[service]" \
    && useradd -u 10001 -M -d /tmp codebrief \
    && rm -rf /app/src/codebrief/web_ts
USER 10001
EXPOSE 8165
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8165/healthz').status==200 else 1)"
CMD ["sh", "-c", "uvicorn 'codebrief.web:create_app' --factory --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips=${FORWARDED_ALLOW_IPS}"]
