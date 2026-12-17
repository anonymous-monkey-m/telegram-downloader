FROM python:3.11-slim

RUN apt-get update -qq \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -U -r requirements.txt

COPY bot/ ./bot/
COPY migrations/ ./migrations/

ENV PYTHONUNBUFFERED=1
ENV LONG_POLL=1
ENV STATE_DB=/data/state.db

RUN mkdir -p /data

CMD ["python3", "bot/bot.py"]
