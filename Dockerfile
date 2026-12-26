FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Europe/Moscow \
    DB_PATH=/data/media_bot.db \
    HEARTBEAT_FILE=/data/heartbeat

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
COPY handlers/ ./handlers/

RUN groupadd --gid 10001 mediabot \
    && useradd --uid 10001 --gid mediabot --no-create-home --shell /usr/sbin/nologin mediabot \
    && mkdir -p /data \
    && chown -R 10001:10001 /app /data

# база живёт в volume, а не в образе; entrypoint правит владельца volume и сбрасывает uid до 10001
VOLUME /data
USER root

HEALTHCHECK --interval=60s --timeout=10s --start-period=90s --retries=3 \
  CMD python -c "import os,sys,time; p=os.environ.get('HEARTBEAT_FILE','/data/heartbeat'); sys.exit(0 if not os.path.exists(p) or time.time()-os.path.getmtime(p) < 300 else 1)"

ENTRYPOINT ["python", "/app/docker_entrypoint.py"]
CMD ["bot.py"]
