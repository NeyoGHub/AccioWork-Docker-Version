# AccioWork Docker Version

在无头 Linux 服务器上 7×24 小时挂机运行 **Accio Work 网页版**（保活微信渠道等外部通道）的单容器 Docker 方案，内置轻量 Web 控制面板与受鉴权保护的远程画面（noVNC）。

## 架构概览

```mermaid
flowchart LR
    U["浏览器 (电脑 / 手机)"] -->|"HTTPS + Cookie"| RP["外部反代 (Nginx / Caddy / NPM)"]
    RP -->|"HTTP + WebSocket"| NG["容器内 Nginx (:80)"]
    NG -->|"auth_request /api/auth/verify"| WEB["FastAPI 控制台 (:8000) + CDP 保活"]
    NG -->|"鉴权通过后转发 /vnc/*"| NOVNC["noVNC / Websockify (:6080)"]
    NOVNC --> VNC["x11vnc (127.0.0.1:5900)"]
    VNC <--> XVFB["Xvfb (:99, 1280x800)"]
    WEB -->|"CDP (127.0.0.1:9222)"| CHROME["持久化 Chromium (/data/chrome-profile)"]
    CHROME <--> XVFB
    CHROME <-->|"长连接 / WebSocket"| ACCIO["Accio Work 网页版 (含微信 Channels)"]
```

## 核心特性

- **开箱即用单容器**：内置 `Xvfb` + 持久化 `Chromium` + `x11vnc/noVNC` + `FastAPI` 控制台 + `Nginx`，`supervisord` 统一托管 6 个进程。
- **实时状态监控与定时刷新**：打开控制台即可查看当前在线状态、连续在线时长、最近心跳时间、浏览器内存占用及页面实时截图；支持在页面上配置 **定时自动刷新浏览器**（默认每 30 分钟，范围 5~1440 分钟，遇人机验证自动暂停并提示人工处理）。
- **账密登录 + 安全兜底**：输入 Accio Work 邮箱和密码即可自动点击 `Sign in with password` 填入登录（**密码仅在内存中使用，不落盘**）；遇到滑块人机验证或微信扫码配对时，可直接展开面板内置的 **实时远程画面（noVNC）** 手动完成操作。
- **登录态持久化**：浏览器配置与 Cookie 保存在宿主机的 `./data/chrome-profile`，容器重启不掉线。
- **安全隔离**：VNC 仅监听容器内部 `127.0.0.1`（禁用 IPv6），所有状态接口、截图和远程画面均受控制台密码 + 签名 Cookie 保护。

---

## 环境要求

- Linux 服务器（x86_64，建议内存 **≥ 2 GB**，可用磁盘 **≥ 3 GB**）
- 已安装 **Docker** 与 **Docker Compose**

---

## 快速安装（推荐）

### 方式一：从 GitHub 克隆部署

```bash
git clone https://github.com/NeyoGHub/AccioWork-Docker-Version.git
cd AccioWork-Docker-Version
chmod +x install.sh uninstall.sh
./install.sh
```

### 方式二：使用安装包部署

```bash
tar -xzf acciowork-keeper-docker.tar.gz
cd acciowork-keeper
chmod +x install.sh uninstall.sh
./install.sh
```

国内服务器构建镜像可追加 `--cn` 参数开启清华源 APT / PyPI 加速：

```bash
./install.sh --cn
```

### 常用安装参数

```bash
# 指定端口、监听地址和控制台密码（前方有 Nginx/Caddy/NPM 反代时推荐绑定 127.0.0.1）
./install.sh --port 8080 --bind 127.0.0.1 --password YourStrongPassword --cn
```

安装完成后终端会输出访问地址与随机生成的控制台密码（保存在 `.env` 中）。

---

## 手动 Docker Compose 部署

```bash
cp .env.example .env
# 编辑 .env，填入 PANEL_PASSWORD 与随机 SESSION_SECRET
nano .env
docker compose up -d --build
```

---

## 配置 HTTPS 域名反代（强烈建议）

控制台涉及账号登录与远程画面控制，公网访问建议套一层 HTTPS 反向代理，并透传 **WebSocket** 以保证内置 noVNC 画面正常连接：

```nginx
server {
    listen 443 ssl http2;
    server_name accio.example.com;

    # ssl_certificate ...;
    # ssl_certificate_key ...;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 3600s;
    }
}
```

---

## 首次使用说明

1. 浏览器打开控制台地址，输入安装时显示的 **控制台密码** 解锁面板。
2. 在 **Accio Work 账号登录** 卡片输入 Accio Work 邮箱与密码，点击 **「登录并后台挂机」**。
3. 若首次新 IP 登录触发滑块或安全验证，面板会自动展开 **「实时远程画面」**，用鼠标手动完成一次验证即可。
4. 登录成功后，点击 **「微信渠道页 (Channels)」** 确认或扫码绑定微信渠道，之后即可关闭本地浏览器长期挂机。

---

## 常用运维命令

```bash
# 查看实时日志
docker compose logs -f

# 重启容器
docker compose restart

# 修改控制台密码：编辑 .env 中的 PANEL_PASSWORD 后重建容器
nano .env && docker compose up -d

# 停止并卸载（默认保留 ./data 登录态；加 --purge 一并清除数据和配置）
./uninstall.sh
```
