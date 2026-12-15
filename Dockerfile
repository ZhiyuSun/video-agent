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

COPY . .

EXPOSE 8763
CMD ["uvicorn", "service.app:app", "--host", "0.0.0.0", "--port", "8763"]
