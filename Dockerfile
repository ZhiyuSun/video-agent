FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/app/cache/huggingface

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-noto-cjk libgomp1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-asr.txt requirements-retrieval.txt requirements-service.txt ./
ARG PIP_INDEX_URL
RUN python -m pip install --no-cache-dir -r requirements-service.txt -r requirements-retrieval.txt

COPY requirements-render.txt ./
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
ARG PLAYWRIGHT_DOWNLOAD_HOST
RUN python -m pip install --no-cache-dir -r requirements-render.txt \
    && python -m playwright install --with-deps --only-shell chromium \
    && chmod -R a+rX /opt/playwright \
    && rm -rf /var/lib/apt/lists/*

ARG APP_UID=1000
ARG APP_GID=1000
RUN if ! getent group "${APP_GID}" >/dev/null; then groupadd --gid "${APP_GID}" app; fi \
    && useradd --uid "${APP_UID}" --gid "${APP_GID}" --create-home app
COPY --chown=app . .
RUN mkdir -p /app/runs /app/cache /app/memory/channels \
    && chown app:"${APP_GID}" /app/runs /app/cache /app/memory/channels
ENV HOME=/home/app
USER app

EXPOSE 8763
CMD ["uvicorn", "service.app:app", "--host", "0.0.0.0", "--port", "8763"]
