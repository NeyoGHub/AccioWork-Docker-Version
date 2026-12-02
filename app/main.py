import asyncio
import hmac
import logging
import os
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel

from browser_controller import AccioBrowserController

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("acciowork.web")


def _load_env_file(path: str) -> None:
    if not path or not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            os.environ.setdefault(k.strip(), v)


# Precedence: real env vars > ENV_FILE > /data/.auto_env > native .env > local .env
for _env_candidate in (
    os.environ.get("ENV_FILE", ""),
    "/data/.auto_env",
    "/opt/acciowork-keeper/.env",
    str(Path(__file__).resolve().parent.parent / ".env"),
):
    _load_env_file(_env_candidate)

PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "dev-insecure-secret-change-me")
ACCIO_APP_URL = os.environ.get("ACCIO_APP_URL", "https://www.accio.com/work/app")
ACCIO_CHANNELS_URL = os.environ.get("ACCIO_CHANNELS_URL", "https://www.accio.com/work/app/channels")
CDP_URL = os.environ.get("CDP_URL", "http://127.0.0.1:9222")
CHECK_INTERVAL_SEC = int(os.environ.get("CHECK_INTERVAL_SEC", "30"))
AUTO_REFRESH_MINUTES = int(os.environ.get("AUTO_REFRESH_MINUTES", "30"))
SETTINGS_FILE = os.environ.get("SETTINGS_FILE") or str(
    Path(os.environ.get("CHROME_PROFILE_DIR", "/opt/acciowork-keeper/chrome-profile")).parent / "settings.json"
)
BROWSER_RESTART_CMD = os.environ.get(
    "BROWSER_RESTART_CMD",
    "sudo /usr/bin/systemctl restart accio-browser.service",
)

SESSION_COOKIE_NAME = "accio_panel_session"
SESSION_MAX_AGE = 30 * 86400

serializer = URLSafeTimedSerializer(SESSION_SECRET, salt="accio-panel-auth")
controller = AccioBrowserController(
    cdp_url=CDP_URL,
    app_url=ACCIO_APP_URL,
    channels_url=ACCIO_CHANNELS_URL,
    restart_cmd=BROWSER_RESTART_CMD,
    auto_refresh_minutes=AUTO_REFRESH_MINUTES,
    settings_file=SETTINGS_FILE,
)

# Simple in-memory rate limit for panel password attempts: max 10 failures / 5 min per IP
_failed_attempts: dict[str, list[float]] = defaultdict(list)


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _is_authenticated(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return False
    try:
        data = serializer.loads(token, max_age=SESSION_MAX_AGE)
        return isinstance(data, dict) and data.get("auth") is True
    except (BadSignature, SignatureExpired):
        return False


def require_panel_auth(request: Request) -> None:
    if not _is_authenticated(request):
        raise HTTPException(status_code=401, detail="Unauthorized")


async def _keepalive_loop() -> None:
    while True:
        try:
            await controller.keepalive_tick()
        except Exception as e:
            logger.exception("Keepalive loop error: %s", e)
        await asyncio.sleep(CHECK_INTERVAL_SEC)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_keepalive_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await controller.shutdown()


app = FastAPI(title="Accio Work Keepalive Console", lifespan=lifespan)
STATIC_DIR = Path(__file__).resolve().parent / "static"


class PanelLoginReq(BaseModel):
    password: str


class AccioLoginReq(BaseModel):
    account: str
    password: str


class NavigateReq(BaseModel):
    target: Literal["home", "channels"]


class AutoRefreshReq(BaseModel):
    enabled: bool
    interval_minutes: int = 30


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/health")
async def health() -> dict:
    return {"ok": True}


@app.post("/api/auth/login")
async def panel_login(body: PanelLoginReq, request: Request, response: Response) -> dict:
    ip = _client_ip(request)
    now = time.time()
    recent = [t for t in _failed_attempts[ip] if now - t < 300]
    _failed_attempts[ip] = recent
    if len(recent) >= 10:
        raise HTTPException(status_code=429, detail="尝试次数过多，请 5 分钟后再试")

    if not PANEL_PASSWORD or not hmac.compare_digest(body.password, PANEL_PASSWORD):
        _failed_attempts[ip].append(now)
        raise HTTPException(status_code=401, detail="面板密码错误")

    _failed_attempts.pop(ip, None)
    token = serializer.dumps({"auth": True, "ts": int(now)})
    is_https = request.headers.get("x-forwarded-proto", "").lower() == "https" or request.url.scheme == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )
    return {"ok": True}


@app.post("/api/auth/logout")
async def panel_logout(response: Response) -> dict:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/auth/verify")
async def panel_verify(request: Request) -> JSONResponse:
    if not _is_authenticated(request):
        return JSONResponse({"ok": False}, status_code=401)
    return JSONResponse({"ok": True}, status_code=200)


@app.get("/api/status", dependencies=[Depends(require_panel_auth)])
async def get_status() -> dict:
    return await controller.get_status()


@app.get("/api/screenshot", dependencies=[Depends(require_panel_auth)])
async def get_screenshot() -> Response:
    try:
        img = await controller.take_screenshot()
        return Response(content=img, media_type="image/png", headers={"Cache-Control": "no-store"})
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"截图失败: {e}")


@app.post("/api/accio/login", dependencies=[Depends(require_panel_auth)])
async def accio_login(body: AccioLoginReq) -> dict:
    try:
        return await controller.login(body.account, body.password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Accio login failed")
        raise HTTPException(status_code=500, detail=f"登录执行异常: {e}")


@app.post("/api/accio/navigate", dependencies=[Depends(require_panel_auth)])
async def accio_navigate(body: NavigateReq) -> dict:
    return await controller.navigate(body.target)


@app.post("/api/accio/reload", dependencies=[Depends(require_panel_auth)])
async def accio_reload() -> dict:
    return await controller.reload()


@app.post("/api/accio/auto-refresh", dependencies=[Depends(require_panel_auth)])
async def accio_auto_refresh(body: AutoRefreshReq) -> dict:
    try:
        return await controller.set_auto_refresh(body.enabled, body.interval_minutes)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/accio/logout", dependencies=[Depends(require_panel_auth)])
async def accio_logout() -> dict:
    return await controller.logout_accio()


@app.post("/api/accio/restart-browser", dependencies=[Depends(require_panel_auth)])
async def accio_restart_browser() -> dict:
    try:
        return await controller.restart_browser()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
