# Base pinned by digest (mutable tag python:3.15-alpine as of 2026-12-26); dependabot/docker refreshes it.
FROM python:3.15-alpine@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt requirements.lock ./
# --require-hashes: every artifact is pinned to its sha256 (requirements.lock is generated
# from the resolved dependency set, so no unpinned network download happens here).
# APK_REFRESH busts the BuildKit cache for the apk upgrade (the build caches this layer, so
# a freshly published Alpine security fix would otherwise be skipped until the ARG changes).
ARG APK_REFRESH=2026-12-31
RUN echo "apk refresh ${APK_REFRESH}" \
 && apk upgrade --no-cache \
 && pip install --no-cache-dir --require-hashes -r requirements.lock \
 && pip uninstall -y setuptools \
 && addgroup -S app \
 && adduser -S -D -H -u 10001 -G app app \
 && mkdir -p /data /logs && chown 10001:10001 /data /logs
COPY reddit_api.py wiki_sync.py app.py ./
COPY static ./static
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD ["wget", "-q", "-O-", "http://127.0.0.1:8080/healthz"]
CMD ["python", "-u", "/app/app.py"]
