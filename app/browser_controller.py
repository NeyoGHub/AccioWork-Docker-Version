import asyncio
import json
import logging
import os
import re
import shlex
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from playwright.async_api import Browser, BrowserContext, Frame, Page, Playwright, async_playwright

logger = logging.getLogger("acciowork.browser")

HARD_CAPTCHA_KEYWORDS = (
    "baxia",
    "punish",
    "nc_1_n1z",
    "captcha",
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "drag the slider",
    "slide to verify",
    "安全验证",
    "滑动验证",
    "拖动滑块",
    "图形验证码",
    "verify your identity",
    "security verification",
)

OTP_KEYWORDS = (
    "verification code",
    "验证码",
    "短信验证",
    "邮箱验证",
)

PASSWORD_SWITCH_SELECTORS = (
    'a:has-text("Sign in with password")',
    'a[class*="passwordLink"]',
    'button:has-text("Sign in with password")',
    'a:has-text("Use password")',
    'a:has-text("密码登录")',
    'a:has-text("使用密码登录")',
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _mask_account(account: str) -> str:
    account = (account or "").strip()
    if not account:
        return ""
    if "@" in account:
        local, domain = account.split("@", 1)
        prefix = local[:2] if len(local) >= 2 else local[:1]
        return f"{prefix}***@{domain}"
    if len(account) <= 4:
        return account[0] + "***"
    return account[:2] + "***" + account[-2:]


def _read_chromium_memory_mb() -> float:
    """Sum unique/proportional memory (MiB) of running chromium processes via /proc."""
    total_kb = 0
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            try:
                with open(f"/proc/{entry.name}/comm", "r", encoding="utf-8", errors="ignore") as f:
                    comm = f.read().strip().lower()
                if "chrom" not in comm:
                    continue
                # Prefer Pss from smaps_rollup to avoid double-counting shared libraries
                pss_kb = None
                try:
                    with open(f"/proc/{entry.name}/smaps_rollup", "r", encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            if line.startswith("Pss:"):
                                parts = line.split()
                                if len(parts) >= 2 and parts[1].isdigit():
                                    pss_kb = int(parts[1])
                                break
                except OSError:
                    pss_kb = None

                if pss_kb is not None:
                    total_kb += pss_kb
                    continue

                with open(f"/proc/{entry.name}/status", "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            parts = line.split()
                            if len(parts) >= 2 and parts[1].isdigit():
                                total_kb += int(parts[1])
                            break
            except OSError:
                continue
    except OSError:
        return 0.0
    return round(total_kb / 1024.0, 1)


class AccioBrowserController:
    """Manages a persistent Chromium instance via CDP to keep Accio Work online."""

    def __init__(
        self,
        cdp_url: str,
        app_url: str,
        channels_url: str,
        restart_cmd: str = "sudo /usr/bin/systemctl restart accio-browser.service",
        auto_refresh_minutes: int = 30,
        settings_file: Optional[str] = None,
    ) -> None:
        self.cdp_url = cdp_url
        self.app_url = app_url
        self.channels_url = channels_url
        self.restart_cmd = restart_cmd
        self.settings_file = settings_file

        self._lock = asyncio.Lock()
        self._pw: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._attached_pages: set[int] = set()

        self._status: str = "offline"
        self._message: str = "等待检查状态"
        self._online_since: Optional[float] = None
        self._last_check_at: Optional[str] = None
        self._account_hint: str = ""
        self._last_vps_status: Optional[dict[str, Any]] = None
        self._last_ws_activity: Optional[float] = None
        self._last_error: str = ""
        self._force_verification: bool = False

        if auto_refresh_minutes <= 0:
            self._auto_refresh_minutes = 0
        else:
            self._auto_refresh_minutes = max(5, min(1440, int(auto_refresh_minutes)))
        self._last_refresh_ts: float = time.time()
        self._last_refresh_at: Optional[str] = None
        self._refresh_count: int = 0
        self._load_settings()

    def _load_settings(self) -> None:
        if not self.settings_file or not os.path.exists(self.settings_file):
            return
        try:
            with open(self.settings_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            val = data.get("auto_refresh_minutes")
            if isinstance(val, int) and (val == 0 or 5 <= val <= 1440):
                self._auto_refresh_minutes = val
        except Exception as e:
            logger.warning("Failed to load settings file %s: %s", self.settings_file, e)

    def _save_settings(self) -> None:
        if not self.settings_file:
            return
        path = Path(self.settings_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"auto_refresh_minutes": self._auto_refresh_minutes}, f)
        os.replace(tmp, path)

    async def shutdown(self) -> None:
        """Close Playwright client handles cleanly without terminating Chromium."""
        async with self._lock:
            if self._browser:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            if self._pw:
                try:
                    await self._pw.stop()
                except Exception:
                    pass
                self._pw = None
            self._attached_pages.clear()

    async def _ensure_connected(self) -> tuple[BrowserContext, Page]:
        if self._pw is None:
            self._pw = await async_playwright().start()

        if self._browser is not None and self._browser.is_connected():
            try:
                ctx = self._browser.contexts[0]
                page = self._pick_primary_page(ctx)
                self._attach_listeners(page)
                return ctx, page
            except Exception:
                self._browser = None

        self._attached_pages.clear()
        self._browser = await self._pw.chromium.connect_over_cdp(self.cdp_url, timeout=8000)
        ctx = self._browser.contexts[0] if self._browser.contexts else await self._browser.new_context()
        page = self._pick_primary_page(ctx)
        if not page:
            page = await ctx.new_page()
            await page.goto(self.app_url, wait_until="domcontentloaded", timeout=30000)
        self._attach_listeners(page)
        return ctx, page

    def _pick_primary_page(self, ctx: BrowserContext) -> Optional[Page]:
        if not ctx.pages:
            return None
        for pg in ctx.pages:
            if "accio.com" in (pg.url or ""):
                return pg
        return ctx.pages[0]

    def _pick_frontmost_page(self, ctx: BrowserContext) -> Optional[Page]:
        if not ctx.pages:
            return None
        # Prefer a popup window if one is currently open (e.g. SSO / verification)
        if len(ctx.pages) > 1:
            for pg in reversed(ctx.pages):
                if pg.url and pg.url != "about:blank":
                    return pg
        return self._pick_primary_page(ctx)

    def _attach_listeners(self, page: Page) -> None:
        pid = id(page)
        if pid in self._attached_pages:
            return
        self._attached_pages.add(pid)

        async def on_response(resp) -> None:
            url = resp.url or ""
            if "/api/vps/web/getVPSStatus" in url or "/api/vps/web/createSession" in url:
                try:
                    if resp.status == 200:
                        data = await resp.json()
                        if isinstance(data, dict):
                            self._last_vps_status = data
                except Exception:
                    pass

        def on_websocket(ws) -> None:
            self._last_ws_activity = time.time()

            def _touch(_payload=None) -> None:
                self._last_ws_activity = time.time()

            ws.on("framesent", _touch)
            ws.on("framereceived", _touch)

        page.on("response", lambda r: asyncio.create_task(on_response(r)))
        page.on("websocket", on_websocket)

    async def _is_authed(self, ctx: BrowserContext) -> bool:
        try:
            cookies = await ctx.cookies(["https://www.accio.com", "https://accio.com"])
        except Exception:
            cookies = await ctx.cookies()
        cookie_map = {c["name"]: c["value"] for c in cookies}
        xman_i = cookie_map.get("xman_i", "").strip()
        xman_us_t = cookie_map.get("xman_us_t", "")
        if not xman_i:
            return False
        if xman_us_t and "sign=n" in xman_us_t and "sign=y" not in xman_us_t:
            return False
        return True

    async def _detect_verification_or_expired(self, ctx: BrowserContext, page: Page) -> tuple[bool, bool, str]:
        """Inspect pages/frames for CAPTCHA/2FA challenges or expired session banners."""
        has_captcha = False
        has_expired = False
        snippet = ""

        pages_to_scan = list(ctx.pages) if ctx.pages else [page]
        for pg in pages_to_scan:
            url_low = (pg.url or "").lower()
            if any(k in url_low for k in ("punish", "captcha", "verify", "sec.alibaba", "passport")):
                if "login" not in url_low or "verify" in url_low or "captcha" in url_low:
                    has_captcha = True
            for fr in pg.frames:
                fr_url = (fr.url or "").lower()
                if any(k in fr_url for k in ("baxia", "punish", "captcha", "nocaptcha", "cf-chl", "hcaptcha", "recaptcha")):
                    has_captcha = True
                try:
                    info = await fr.evaluate("""() => {
                        const txt = (document.body ? document.body.innerText : '').trim();
                        const hasSlider = !!document.querySelector('#nc_1_n1z, .nc-container, .baxia-dialog, iframe[src*="punish"], iframe[src*="captcha"]');
                        const hasPasswordSwitch = !!document.querySelector('a[class*="passwordLink"]') || /sign in with password|使用密码登录|密码登录/i.test(txt);
                        return { txt: txt.slice(0, 1500), hasSlider, hasPasswordSwitch };
                    }""")
                    txt_low = (info.get("txt") or "").lower()
                    if info.get("hasSlider"):
                        has_captcha = True
                    if any(kw in txt_low for kw in HARD_CAPTCHA_KEYWORDS):
                        has_captcha = True
                    if not info.get("hasPasswordSwitch") and any(kw in txt_low for kw in OTP_KEYWORDS):
                        has_captcha = True
                    if "session expired" in txt_low or "please sign in again" in txt_low or "登录已过期" in txt_low:
                        has_expired = True
                    if not snippet and info.get("txt"):
                        snippet = info["txt"][:200]
                except Exception:
                    continue

        return has_captcha, has_expired, snippet

    async def _refresh_status_unlocked(self) -> dict[str, Any]:
        mem_mb = _read_chromium_memory_mb()
        try:
            ctx, page = await self._ensure_connected()
        except Exception as e:
            self._status = "browser_down"
            self._online_since = None
            self._last_check_at = _now_iso()
            self._message = f"后台浏览器未连接: {e}"
            return self._build_payload(current_url="", page_title="", mem_mb=mem_mb)

        current_url = page.url or ""
        try:
            page_title = await page.title()
        except Exception:
            page_title = ""

        authed = await self._is_authed(ctx)
        has_captcha, has_expired, _ = await self._detect_verification_or_expired(ctx, page)

        login_overlay_visible = False
        try:
            overlay = page.locator('iframe[data-purpose="login-overlay-iframe"]')
            if await overlay.count() > 0 and await overlay.first.is_visible():
                login_overlay_visible = True
        except Exception:
            pass

        if has_captcha:
            self._status = "needs_verification"
            self._online_since = None
            self._message = "检测到人机滑块或安全验证，已暂停自动刷新，请展开下方「实时远程画面」手动完成验证"
        elif self._force_verification:
            if authed and not login_overlay_visible and "accio.com/work/app" in current_url:
                self._force_verification = False
                self._status = "online"
                if self._online_since is None:
                    self._online_since = time.time()
                self._message = "已登录并保持在线运行"
            else:
                self._status = "needs_verification"
                self._online_since = None
                self._message = "检测到安全验证或人机校验，请展开下方「实时远程画面」手动完成验证"
        elif authed and not has_expired and not login_overlay_visible:
            self._status = "online"
            if self._online_since is None:
                self._online_since = time.time()
            self._last_error = ""
            self._message = "已登录并保持在线运行"
        else:
            self._status = "offline"
            self._online_since = None
            if has_expired:
                self._message = "登录会话已过期，请重新登录"
            elif self._last_error:
                self._message = self._last_error
            else:
                self._message = "未登录 Accio Work，请在下方输入账号密码登录"

        self._last_check_at = _now_iso()
        return self._build_payload(current_url=current_url, page_title=page_title, mem_mb=mem_mb)

    def _build_payload(self, current_url: str, page_title: str, mem_mb: float) -> dict[str, Any]:
        uptime = int(time.time() - self._online_since) if self._online_since else 0
        ws_age = int(time.time() - self._last_ws_activity) if self._last_ws_activity else None
        next_refresh_sec = None
        if self._auto_refresh_minutes >= 5 and self._status == "online":
            elapsed = time.time() - self._last_refresh_ts
            next_refresh_sec = max(0, int(self._auto_refresh_minutes * 60 - elapsed))
        return {
            "status": self._status,
            "message": self._message,
            "online_since": (
                datetime.fromtimestamp(self._online_since).strftime("%Y-%m-%d %H:%M:%S")
                if self._online_since
                else None
            ),
            "uptime_seconds": uptime,
            "last_check_at": self._last_check_at,
            "current_url": current_url,
            "page_title": page_title,
            "account_hint": self._account_hint,
            "vps_status": self._last_vps_status,
            "last_ws_activity_sec_ago": ws_age,
            "browser_mem_mb": mem_mb,
            "auto_refresh_enabled": self._auto_refresh_minutes >= 5,
            "auto_refresh_minutes": self._auto_refresh_minutes,
            "last_refresh_at": self._last_refresh_at,
            "next_refresh_in_seconds": next_refresh_sec,
            "refresh_count": self._refresh_count,
        }

    async def get_status(self) -> dict[str, Any]:
        async with self._lock:
            return await self._refresh_status_unlocked()

    async def _find_login_frame(self, ctx: BrowserContext, page: Page) -> Optional[Frame]:
        for pg in ctx.pages:
            for fr in pg.frames:
                if "accio.com/login" in (fr.url or "") or "passport" in (fr.url or "") or "login" in (fr.url or ""):
                    try:
                        if await fr.locator("input").count() > 0:
                            return fr
                    except Exception:
                        continue
        for fr in page.frames:
            try:
                if await fr.locator('input[name="email"], input[type="email"], input[type="password"]').count() > 0:
                    return fr
            except Exception:
                continue
        return None

    async def _extract_visible_error(self, ctx: BrowserContext) -> str:
        selectors = [
            ".ant-form-item-explain-error",
            ".ant-message-error",
            ".xman-error",
            "[role='alert']",
            ".error-msg",
            ".next-feedback-error",
        ]
        for pg in ctx.pages:
            for fr in pg.frames:
                for sel in selectors:
                    try:
                        loc = fr.locator(sel)
                        if await loc.count() > 0 and await loc.first.is_visible():
                            txt = (await loc.first.inner_text()).strip()
                            if txt:
                                return txt[:180]
                    except Exception:
                        continue
        return ""

    async def login(self, account: str, password: str) -> dict[str, Any]:
        """Fill Accio Work login form without ever persisting the plaintext password."""
        account = account.strip()
        if not account or not password:
            raise ValueError("账号和密码不能为空")

        async with self._lock:
            self._status = "logging_in"
            self._last_error = ""
            self._force_verification = False
            self._account_hint = _mask_account(account)

            ctx, page = await self._ensure_connected()

            if await self._is_authed(ctx):
                overlay = page.locator('iframe[data-purpose="login-overlay-iframe"]')
                if await overlay.count() == 0 or not await overlay.first.is_visible():
                    return await self._refresh_status_unlocked()

            if "accio.com/work" not in (page.url or ""):
                await page.goto(self.app_url, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(2)

            # Ensure login overlay is open and starts on email input (reload if stuck on verifyCode/step2)
            login_frame = await self._find_login_frame(ctx, page)
            if login_frame is not None:
                email_check = login_frame.locator(
                    'input[name="email"], input[autocomplete="email"], input[type="email"]'
                )
                if await email_check.count() == 0 or not await email_check.first.is_visible():
                    await page.goto(self.app_url, wait_until="domcontentloaded", timeout=30000)
                    for _ in range(12):
                        await asyncio.sleep(0.5)
                        login_frame = await self._find_login_frame(ctx, page)
                        if login_frame is not None:
                            email_check = login_frame.locator(
                                'input[name="email"], input[autocomplete="email"], input[type="email"]'
                            )
                            if await email_check.count() > 0 and await email_check.first.is_visible():
                                break

            if login_frame is None:
                for btn_sel in (
                    'button:has-text("Sign in / Sign up")',
                    'button:has-text("Sign in")',
                    'button:has-text("Log in")',
                    'button:has-text("登录")',
                ):
                    loc = page.locator(btn_sel)
                    if await loc.count() > 0 and await loc.first.is_visible():
                        try:
                            await loc.first.click(timeout=5000)
                            await asyncio.sleep(2)
                            break
                        except Exception:
                            pass
                login_frame = await self._find_login_frame(ctx, page)

            if login_frame is None:
                self._force_verification = True
                self._status = "needs_verification"
                self._message = "未能自动定位登录表单，请打开下方「实时远程画面」手动完成登录"
                return await self._refresh_status_unlocked()

            # Step 1: Fill email / account if password input is not yet visible
            email_loc = login_frame.locator(
                'input[name="email"], input[autocomplete="email"], input[type="email"], input.xman-input, input[type="text"]'
            )
            pwd_loc = login_frame.locator('input[type="password"]')

            if await email_loc.count() > 0 and await email_loc.first.is_visible():
                await email_loc.first.fill(account)
                await asyncio.sleep(0.3)

                # If password input isn't visible yet, click Continue / Next
                if await pwd_loc.count() == 0 or not await pwd_loc.first.is_visible():
                    for step_btn in (
                        'button:has-text("Continue")',
                        'button:has-text("Next")',
                        'button:has-text("下一步")',
                        'button:has-text("继续")',
                        'button.ant-btn-primary',
                        'button[type="submit"]',
                    ):
                        bloc = login_frame.locator(step_btn)
                        if await bloc.count() > 0 and await bloc.first.is_visible():
                            await bloc.first.click()
                            break

                    # Wait for password field, switching from verifyCode via "Sign in with password" if shown
                    switched_to_password = False
                    for _ in range(16):
                        await asyncio.sleep(0.7)
                        login_frame = await self._find_login_frame(ctx, page) or login_frame
                        pwd_loc = login_frame.locator('input[type="password"]')
                        if await pwd_loc.count() > 0 and await pwd_loc.first.is_visible():
                            break

                        if not switched_to_password:
                            for sw_sel in PASSWORD_SWITCH_SELECTORS:
                                sw_loc = login_frame.locator(sw_sel)
                                if await sw_loc.count() > 0 and await sw_loc.first.is_visible():
                                    logger.info("Clicking password switch selector: %s", sw_sel)
                                    await sw_loc.first.click()
                                    switched_to_password = True
                                    await asyncio.sleep(0.6)
                                    break
                            if switched_to_password:
                                continue

                        has_cap, _, _ = await self._detect_verification_or_expired(ctx, page)
                        if has_cap:
                            self._force_verification = True
                            return await self._refresh_status_unlocked()
                        err = await self._extract_visible_error(ctx)
                        if err:
                            self._last_error = f"登录提示: {err}"
                            return await self._refresh_status_unlocked()

            # Step 2: Fill password and submit
            login_frame = await self._find_login_frame(ctx, page) or login_frame
            pwd_loc = login_frame.locator('input[type="password"]')
            if await pwd_loc.count() > 0 and await pwd_loc.first.is_visible():
                await pwd_loc.first.fill(password)
                await asyncio.sleep(0.3)
                submitted = False
                for sub_btn in (
                    'button[type="submit"]',
                    'button:has-text("Sign in")',
                    'button:has-text("Log in")',
                    'button:has-text("Continue")',
                    'button:has-text("登录")',
                    'button.ant-btn-primary',
                ):
                    bloc = login_frame.locator(sub_btn)
                    if await bloc.count() > 0 and await bloc.first.is_visible():
                        await bloc.first.click()
                        submitted = True
                        break
                if not submitted:
                    await pwd_loc.first.press("Enter")
            else:
                self._force_verification = True
                self._message = "未检测到密码输入框（可能需验证码或第三方验证），请在「实时远程画面」中继续"
                return await self._refresh_status_unlocked()

            # Step 3: Poll up to 18s for login completion, CAPTCHA, or error
            for _ in range(18):
                await asyncio.sleep(1)
                if await self._is_authed(ctx):
                    overlay = page.locator('iframe[data-purpose="login-overlay-iframe"]')
                    if await overlay.count() == 0 or not await overlay.first.is_visible():
                        self._force_verification = False
                        self._last_error = ""
                        return await self._refresh_status_unlocked()

                has_cap, _, _ = await self._detect_verification_or_expired(ctx, page)
                if has_cap:
                    self._force_verification = True
                    return await self._refresh_status_unlocked()

                err = await self._extract_visible_error(ctx)
                if err:
                    self._last_error = f"登录失败: {err}"
                    return await self._refresh_status_unlocked()

            # Still pending after 18s -> ask user to check live view
            self._force_verification = True
            return await self._refresh_status_unlocked()

    async def take_screenshot(self) -> bytes:
        async with self._lock:
            ctx, page = await self._ensure_connected()
            target = self._pick_frontmost_page(ctx) or page
            return await target.screenshot(type="png", full_page=False)

    async def navigate(self, target: str) -> dict[str, Any]:
        url = self.channels_url if target == "channels" else self.app_url
        async with self._lock:
            _, page = await self._ensure_connected()
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(2)
            return await self._refresh_status_unlocked()

    async def reload(self) -> dict[str, Any]:
        async with self._lock:
            _, page = await self._ensure_connected()
            await page.reload(wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(2)
            self._last_refresh_ts = time.time()
            self._last_refresh_at = _now_iso()
            return await self._refresh_status_unlocked()

    async def set_auto_refresh(self, enabled: bool, interval_minutes: int) -> dict[str, Any]:
        if not enabled:
            new_minutes = 0
        else:
            if interval_minutes < 5 or interval_minutes > 1440:
                raise ValueError("自动刷新间隔必须在 5 到 1440 分钟之间")
            new_minutes = int(interval_minutes)

        async with self._lock:
            self._auto_refresh_minutes = new_minutes
            if new_minutes >= 5:
                self._last_refresh_ts = time.time()
            self._save_settings()
            return await self._refresh_status_unlocked()

    async def logout_accio(self) -> dict[str, Any]:
        async with self._lock:
            ctx, page = await self._ensure_connected()
            await ctx.clear_cookies()
            try:
                await page.evaluate("() => { localStorage.clear(); sessionStorage.clear(); }")
            except Exception:
                pass
            self._online_since = None
            self._last_vps_status = None
            self._force_verification = False
            self._last_error = ""
            await page.goto(self.app_url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(2)
            return await self._refresh_status_unlocked()

    async def restart_browser(self) -> dict[str, Any]:
        async with self._lock:
            if self._browser:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None
            self._attached_pages.clear()
            self._online_since = None
            self._force_verification = False

            cmd_args = shlex.split(self.restart_cmd)
            if not cmd_args:
                raise RuntimeError("未配置浏览器重启命令 (BROWSER_RESTART_CMD)")
            proc = await asyncio.create_subprocess_exec(
                *cmd_args,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f"重启浏览器服务失败: {stderr.decode(errors='replace')}")

            # Wait up to 15s for CDP to recover
            for _ in range(15):
                await asyncio.sleep(1)
                try:
                    await self._ensure_connected()
                    await asyncio.sleep(2)
                    break
                except Exception:
                    continue
            return await self._refresh_status_unlocked()

    async def keepalive_tick(self) -> None:
        """Periodic check to recover crashed/blank tabs, keep session fresh, and run scheduled reload."""
        async with self._lock:
            ctx = None
            page = None
            try:
                ctx, page = await self._ensure_connected()
                url = page.url or ""
                if not url or url == "about:blank" or url.startswith("chrome-error://"):
                    logger.warning("Detected blank/error tab (%s), recovering %s", url, self.app_url)
                    await page.goto(self.app_url, wait_until="domcontentloaded", timeout=30000)
                    await asyncio.sleep(2)
                else:
                    try:
                        await page.bring_to_front()
                    except Exception:
                        pass
            except Exception as e:
                logger.warning("Keepalive tick failed: %s", e)

            await self._refresh_status_unlocked()

            # Scheduled browser reload ONLY while online and free of CAPTCHA/verification
            if (
                ctx is not None
                and page is not None
                and self._auto_refresh_minutes >= 5
                and self._status == "online"
                and (time.time() - self._last_refresh_ts) >= self._auto_refresh_minutes * 60
            ):
                has_cap, _, _ = await self._detect_verification_or_expired(ctx, page)
                if has_cap:
                    logger.warning("Verification challenge detected before scheduled reload; pausing auto-refresh.")
                    await self._refresh_status_unlocked()
                    return
                try:
                    logger.info("Scheduled auto-refresh triggered (interval=%d min)", self._auto_refresh_minutes)
                    await page.reload(wait_until="domcontentloaded", timeout=30000)
                    await asyncio.sleep(2)
                    self._last_refresh_ts = time.time()
                    self._last_refresh_at = _now_iso()
                    self._refresh_count += 1
                    await self._refresh_status_unlocked()
                except Exception as e:
                    logger.warning("Scheduled auto-refresh failed: %s", e)
