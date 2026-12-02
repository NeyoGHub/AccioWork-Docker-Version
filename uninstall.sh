#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

PURGE=0
if [ "${1:-}" = "--purge" ]; then
  PURGE=1
fi

if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE=(docker-compose)
else
  echo "错误: 未检测到 docker compose 或 docker-compose。" >&2
  exit 1
fi

echo "[*] 正在停止并移除容器..."
"${COMPOSE[@]}" down

if [ "$PURGE" -eq 1 ]; then
  rm -rf ./data .env
  echo "[*] 已清除 ./data 与 .env"
else
  read -r -p "是否同时删除持久化登录数据 (./data) 和配置 (.env)? [y/N] " ans
  case "${ans:-N}" in
    y|Y|yes|YES)
      rm -rf ./data .env
      echo "[*] 已清除 ./data 与 .env"
      ;;
    *)
      echo "[*] 已保留 ./data 与 .env（下次部署可直接复用登录态）"
      ;;
  esac
fi
