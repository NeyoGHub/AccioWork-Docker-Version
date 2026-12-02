#!/usr/bin/env bash
set -euo pipefail

export DISPLAY=:99
export LANG=zh_CN.UTF-8
export LC_ALL=zh_CN.UTF-8

for _ in $(seq 1 20); do
  if [ -S /tmp/.X11-unix/X99 ]; then
    break
  fi
  sleep 0.5
done

PROFILE_DIR="${CHROME_PROFILE_DIR:-/data/chrome-profile}"
mkdir -p "${PROFILE_DIR}/Default"

if ! pgrep -u accio -x openbox >/dev/null 2>&1; then
  openbox >/dev/null 2>&1 &
  sleep 1
fi

rm -f "${PROFILE_DIR}/SingletonLock" "${PROFILE_DIR}/SingletonCookie" "${PROFILE_DIR}/SingletonSocket"

PREF_FILE="${PROFILE_DIR}/Default/Preferences"
if [ ! -f "${PREF_FILE}" ]; then
  echo '{"performance_tuning":{"high_efficiency_mode":{"state":0}}}' > "${PREF_FILE}"
fi

exec /usr/bin/chromium \
  --no-sandbox \
  --disable-gpu \
  --disable-software-rasterizer \
  --user-data-dir="${PROFILE_DIR}" \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port=9222 \
  --window-position=0,0 \
  --window-size=1280,800 \
  --no-first-run \
  --no-default-browser-check \
  --lang=zh-CN \
  --disable-background-timer-throttling \
  --disable-renderer-backgrounding \
  --disable-backgrounding-occluded-windows \
  --disable-features=CalculateNativeWinOcclusion,HighEfficiencyModeAvailable \
  --js-flags=--max-old-space-size=512 \
  "${ACCIO_APP_URL:-https://www.accio.com/work/app}"
