# 90s test yayini - Render Free (Docker)
# Taban: Python 3.12 slim + ffmpeg (apt). Uygulama $PORT uzerinde sunar.
FROM python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY server.py ./
COPY cihaz.py ./
COPY assets/ ./assets/

ENV PYTHONUNBUFFERED=1
# Render PORT ortam degiskenini kendisi verir; server.py onu okur.
CMD ["python3", "server.py"]
