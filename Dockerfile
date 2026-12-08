# Dockerfile
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN pip install --no-cache-dir \
      trafilatura==1.12.2 \
      lxml==5.3.0 \
      requests==2.32.3 \
      pillow==11.0.0

COPY n2e.py .

RUN mkdir -p /app/out /app/state \
 && useradd -m -u 1000 app \
 && chown -R app:app /app
USER app

ENTRYPOINT ["python", "n2e.py"]

