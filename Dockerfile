FROM python:3.15-alpine
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN apk upgrade --no-cache \
 && pip install --no-cache-dir -r requirements.txt \
 && pip uninstall -y setuptools \
 && addgroup -S app \
 && adduser -S -D -H -u 10001 -G app app \
 && mkdir -p /data && chown 10001:10001 /data
COPY reddit_api.py wiki_sync.py app.py ./
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["wget", "-q", "-O-", "http://127.0.0.1:8080/healthz"]
CMD ["python", "-u", "/app/app.py"]
