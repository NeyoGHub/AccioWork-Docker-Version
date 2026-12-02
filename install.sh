#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

HOST_BIND=""
HOST_PORT=""
PANEL_PASSWORD_ARG=""
USE_CN=0
NO_START=0

usage() {
  cat << 'EOF'
Accio Work 后台挂机控制台 - 一键部署脚本

用法:
  ./install.sh [选项]

选项:
  --port <PORT>       宿主机监听端口 (默认: 8080)
  --bind <IP>         宿主机监听地址 (默认: 0.0.0.0；若前段有 Nginx 反代可设为 127.0.0.1)
  --password <PASS>   指定控制台访问密码 (不指定则自动生成 14 位随机密码)
  --cn                使用清华大学 APT/PyPI 镜像加速构建 (适合国内服务器)
  --no-start          仅生成 .env 并构建镜像，不启动容器
  -h, --help          显示本帮助信息
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --port)
      [ $# -ge 2 ] || { echo "错误: --port 需要参数" >&2; exit 1; }
      HOST_PORT="$2"
      shift 2
      ;;
    --bind)
      [ $# -ge 2 ] || { echo "错误: --bind 需要参数" >&2; exit 1; }
      HOST_BIND="$2"
      shift 2
      ;;
    --password)
      [ $# -ge 2 ] || { echo "错误: --password 需要参数" >&2; exit 1; }
      PANEL_PASSWORD_ARG="$2"
      shift 2
      ;;
    --cn)
      USE_CN=1
      shift
      ;;
    --no-start)
      NO_START=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      usage
      exit 1
      ;;
  esac
done

if ! command -v docker >/dev/null 2>&1; then
  echo "错误: 未检测到 docker，请先安装 Docker。" >&2
  echo "官方一键安装参考: curl -fsSL https://get.docker.com | sh" >&2
  exit 1
fi

if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE=(docker-compose)
else
  echo "错误: 未检测到 docker compose 或 docker-compose。" >&2
  exit 1
fi

rand_password() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets, string; a=string.ascii_letters+string.digits; print("".join(secrets.choice(a) for _ in range(14)))'
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 16 | tr -dc 'A-Za-z0-9' | head -c 14
  else
    tr -dc 'A-Za-z0-9' </dev/urandom | head -c 14
  fi
}

rand_hex() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import secrets; print(secrets.token_hex(32))'
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  else
    od -An -tx1 -N32 /dev/urandom | tr -d ' \n'
  fi
}

set_env_kv() {
  local key="$1"
  local val="$2"
  local file=".env"
  if grep -q "^${key}=" "$file"; then
    python3 - "$file" "$key" "$val" << 'PY'
import sys
path, key, val = sys.argv[1], sys.argv[2], sys.argv[3]
with open(path, "r", encoding="utf-8") as f:
    lines = f.readlines()
out = []
for line in lines:
    if line.startswith(f"{key}="):
        out.append(f"{key}={val}\n")
    else:
        out.append(line)
with open(path, "w", encoding="utf-8") as f:
    f.writelines(out)
PY
  else
    printf '%s=%s\n' "$key" "$val" >> "$file"
  fi
}

if [ ! -f .env ]; then
  INIT_BIND="${HOST_BIND:-0.0.0.0}"
  INIT_PORT="${HOST_PORT:-8080}"
  INIT_PASS="${PANEL_PASSWORD_ARG:-$(rand_password)}"
  INIT_SECRET="$(rand_hex)"
  INIT_APT=""
  INIT_PIP=""
  if [ "$USE_CN" -eq 1 ]; then
    INIT_APT="mirrors.tuna.tsinghua.edu.cn"
    INIT_PIP="https://pypi.tuna.tsinghua.edu.cn/simple"
  fi

  cat > .env << EOF
HOST_BIND=${INIT_BIND}
HOST_PORT=${INIT_PORT}
PANEL_PASSWORD=${INIT_PASS}
SESSION_SECRET=${INIT_SECRET}
TZ=Asia/Shanghai
CHECK_INTERVAL_SEC=30
AUTO_REFRESH_MINUTES=30
APT_MIRROR=${INIT_APT}
PIP_INDEX_URL=${INIT_PIP}
EOF
  chmod 600 .env
  echo "[*] 已生成配置文件 .env"
else
  echo "[*] 检测到已有 .env，保留原有配置"
  [ -n "$HOST_BIND" ] && set_env_kv "HOST_BIND" "$HOST_BIND"
  [ -n "$HOST_PORT" ] && set_env_kv "HOST_PORT" "$HOST_PORT"
  [ -n "$PANEL_PASSWORD_ARG" ] && set_env_kv "PANEL_PASSWORD" "$PANEL_PASSWORD_ARG"
  if [ "$USE_CN" -eq 1 ]; then
    set_env_kv "APT_MIRROR" "mirrors.tuna.tsinghua.edu.cn"
    set_env_kv "PIP_INDEX_URL" "https://pypi.tuna.tsinghua.edu.cn/simple"
  fi
fi

# Read final config values safely
FINAL_BIND="$(grep '^HOST_BIND=' .env | cut -d= -f2- || echo '0.0.0.0')"
FINAL_PORT="$(grep '^HOST_PORT=' .env | cut -d= -f2- || echo '8080')"
FINAL_PASS="$(grep '^PANEL_PASSWORD=' .env | cut -d= -f2- || true)"

mkdir -p ./data

echo "[*] 正在构建镜像..."
"${COMPOSE[@]}" build

if [ "$NO_START" -eq 1 ]; then
  echo "[*] 已完成构建 (--no-start)，稍后可执行: ${COMPOSE[*]} up -d"
  exit 0
fi

echo "[*] 正在启动容器..."
"${COMPOSE[@]}" up -d

if [ "$FINAL_BIND" = "0.0.0.0" ] || [ "$FINAL_BIND" = "127.0.0.1" ]; then
  PROBE_HOST="127.0.0.1"
else
  PROBE_HOST="$FINAL_BIND"
fi

echo "[*] 等待服务就绪 (http://${PROBE_HOST}:${FINAL_PORT}/api/health)..."
READY=0
for _ in $(seq 1 45); do
  if curl -sf "http://${PROBE_HOST}:${FINAL_PORT}/api/health" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 1
done

echo ""
echo "=========================================================="
if [ "$READY" -eq 1 ]; then
  echo "  Accio Work 后台挂机控制台 部署成功！"
else
  echo "  容器已启动（健康检查暂未响应，请查看日志排查）"
fi
echo "=========================================================="
if [ "$FINAL_BIND" = "0.0.0.0" ]; then
  echo "  访问地址:   http://<你的服务器IP>:${FINAL_PORT}"
else
  echo "  访问地址:   http://${FINAL_BIND}:${FINAL_PORT}"
fi
echo "  控制台密码: ${FINAL_PASS}"
echo "  配置文件:   $(pwd)/.env"
echo "  持久化目录: $(pwd)/data"
echo ""
echo "  常用命令:"
echo "    查看日志: ${COMPOSE[*]} logs -f"
echo "    重启服务: ${COMPOSE[*]} restart"
echo "    停止服务: ${COMPOSE[*]} down"
echo "=========================================================="
