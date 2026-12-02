FROM debian:trixie-slim

ARG APT_MIRROR=""
ARG PIP_INDEX_URL=""

ENV DEBIAN_FRONTEND=noninteractive \
    TZ=Asia/Shanghai \
    LANG=zh_CN.UTF-8 \
    LC_ALL=zh_CN.UTF-8 \
    ACCIO_APP_URL=https://www.accio.com/work/app \
    ACCIO_CHANNELS_URL=https://www.accio.com/work/app/channels \
    CDP_URL=http://127.0.0.1:9222 \
    CHECK_INTERVAL_SEC=30 \
    AUTO_REFRESH_MINUTES=30 \
    SETTINGS_FILE=/data/settings.json \
    CHROME_PROFILE_DIR=/data/chrome-profile \
    BROWSER_RESTART_CMD="supervisorctl -c /etc/supervisor/supervisord.conf restart accio-browser"

RUN set -eux; \
    if [ -n "${APT_MIRROR}" ]; then \
        if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
            sed -i -E "s|https?://deb\.debian\.org|https://${APT_MIRROR}|g; s|https?://security\.debian\.org|https://${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources; \
        fi; \
        if [ -f /etc/apt/sources.list ]; then \
            sed -i -E "s|https?://deb\.debian\.org|https://${APT_MIRROR}|g; s|https?://security\.debian\.org|https://${APT_MIRROR}|g" /etc/apt/sources.list; \
        fi; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        chromium \
        xvfb \
        openbox \
        x11vnc \
        novnc \
        websockify \
        nginx \
        supervisor \
        python3 \
        python3-venv \
        python3-pip \
        fonts-noto-cjk \
        curl \
        ca-certificates \
        procps; \
    rm -rf /var/lib/apt/lists/*

RUN useradd -r -m -d /app -s /bin/bash accio \
    && mkdir -p /app/app /app/scripts /data/chrome-profile /var/run/supervisor

COPY requirements.txt /app/requirements.txt

RUN set -eux; \
    python3 -m venv /app/venv; \
    PIP_ARGS=""; \
    if [ -n "${PIP_INDEX_URL}" ]; then \
        PIP_ARGS="-i ${PIP_INDEX_URL}"; \
    fi; \
    /app/venv/bin/pip install --no-cache-dir ${PIP_ARGS} --upgrade pip; \
    /app/venv/bin/pip install --no-cache-dir ${PIP_ARGS} -r /app/requirements.txt

COPY app/ /app/app/
COPY docker/start-browser.sh /app/scripts/start-browser.sh
COPY docker/start-vnc.sh /app/scripts/start-vnc.sh
COPY docker/entrypoint.sh /app/scripts/entrypoint.sh
COPY docker/supervisord.conf /etc/supervisor/supervisord.conf
COPY docker/nginx.conf /etc/nginx/nginx.conf

RUN chmod 755 /app/scripts/*.sh \
    && chown -R accio:accio /app /data \
    && nginx -t

EXPOSE 80
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD curl -sf http://127.0.0.1/api/health >/dev/null || exit 1

ENTRYPOINT ["/app/scripts/entrypoint.sh"]
