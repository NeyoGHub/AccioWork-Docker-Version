#!/usr/bin/env bash
set -euo pipefail

for _ in $(seq 1 20); do
  if [ -S /tmp/.X11-unix/X99 ]; then
    break
  fi
  sleep 0.5
done

exec /usr/bin/x11vnc \
  -display :99 \
  -rfbport 5900 \
  -listen 127.0.0.1 \
  -no6 \
  -forever \
  -shared \
  -nopw \
  -noxdamage
