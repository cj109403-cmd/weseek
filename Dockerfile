# WeSeek lightweight production image (2C2G friendly, non-root UID 1000)
FROM python:3.12-slim-bookworm

ARG PIP_INDEX_URL=https://pypi.org/simple

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates sqlite3 tzdata ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir --default-timeout=60 -i "$PIP_INDEX_URL" -r requirements.txt

COPY app ./app
COPY config ./config
COPY prompts ./prompts
COPY scripts ./scripts

RUN useradd --uid 1000 --create-home --shell /bin/bash botuser \
    && mkdir -p /app/data \
    && chown -R 1000:1000 /app

USER botuser

EXPOSE 8080

CMD ["python", "-m", "app.main"]
