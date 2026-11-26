FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    CURATOR_DATA_DIR=/data \
    CURATOR_HOST=0.0.0.0 \
    CURATOR_PORT=9132

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY curator ./curator
COPY ldr_client.py ./ldr_client.py
COPY VERSION ./

RUN mkdir -p /data && chown -R 1000:1000 /data
USER 1000:1000
EXPOSE 9132

STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os, urllib.request; port=os.environ.get('CURATOR_PORT','9132'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health/ready', timeout=3)"

ENTRYPOINT ["python", "-m", "curator.server"]
