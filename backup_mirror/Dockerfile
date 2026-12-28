ARG BUILD_FROM=ghcr.io/home-assistant/base:3.23
FROM ${BUILD_FROM}

ENV PYTHONUNBUFFERED=1

RUN apk add --no-cache \
    ca-certificates \
    python3 \
    py3-requests

COPY app /app
COPY rootfs /

RUN chmod a+x /etc/services.d/backup-mirror/run

LABEL \
  org.opencontainers.image.title="Home Assistant Backup Mirror" \
  org.opencontainers.image.description="Mirrors Home Assistant backups to WebDAV/OpenCloud and Google Drive in resumable chunks." \
  org.opencontainers.image.licenses="MIT" \
  io.hass.version="0.4.0" \
  io.hass.type="app" \
  io.hass.arch="aarch64|amd64"

WORKDIR /app
