FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 TZ=Europe/Moscow

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
COPY handlers/ ./handlers/

# база живёт в volume, а не в образе
ENV DB_PATH=/data/media_bot.db
VOLUME /data

CMD ["python", "bot.py"]
