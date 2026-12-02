#!/usr/bin/env bash
set -euo pipefail

mkdir -p /data/chrome-profile/Default /var/run/supervisor /tmp/.X11-unix
chmod 1777 /tmp/.X11-unix

rm -f /data/chrome-profile/SingletonLock \
      /data/chrome-profile/SingletonCookie \
      /data/chrome-profile/SingletonSocket

if [ -z "${PANEL_PASSWORD:-}" ] || [ -z "${SESSION_SECRET:-}" ]; then
  if [ ! -f /data/.auto_env ]; then
    python3 - << 'PY'
import os, secrets, string
alphabet = string.ascii_letters + string.digits
pw = os.environ.get("PANEL_PASSWORD") or "".join(secrets.choice(alphabet) for _ in range(14))
sec = os.environ.get("SESSION_SECRET") or secrets.token_hex(32)
with open("/data/.auto_env", "w", encoding="utf-8") as f:
    f.write(f"PANEL_PASSWORD={pw}\nSESSION_SECRET={sec}\n")
print("==========================================================")
print(f"[acciowork-keeper] Auto-generated PANEL_PASSWORD: {pw}")
print("[acciowork-keeper] Saved to /data/.auto_env inside container")
print("==========================================================")
PY
    chmod 600 /data/.auto_env
  fi
fi

chown -R accio:accio /data
chown root:accio /var/run/supervisor
chmod 0775 /var/run/supervisor

exec /usr/bin/supervisord -c /etc/supervisor/supervisord.conf
