"""Async Turnstile engine — optimized for 4GB RAM, maximum throughput.

Key optimizations:
- Minimal Chrome launch args (no canvas noise, no feature toggles that break Turnstile)
- Pool size tuned for 4GB: 3 contexts = ~400MB Chrome, leaves headroom
- Fast polling (10ms) + immediate click on widget render
- CDP mouse events at exact checkbox offset (30, 34)
- IPv4 pinning for *.challenges.cloudflare.com telemetry hosts
- Real Chrome UA + Client Hints derived from installed version
- Early token detection via DOM attributes + hidden input
- Aggressive context reuse, no per-solve context creation
- Memory-aware: auto-shrink pool if RSS > 3.5GB
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
import re
import shutil
import socket
import tempfile
import time
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote, urlparse

from patchright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)

from solver.browser import BrowserLauncher, _lookup_proxy_geo
from solver.cache import TokenCache
from solver.cloudflare import (
    PageTracker,
    WorkInkSession,
    cf_clearance_value,
    clear_cloudflare_challenge,
    client_hints,
    cookie_objects,
    cookie_strings,
    drive_workink,
    redact_proxy,
)
from solver.constants import DEFAULT_UA, WIDGET_TYPES
from solver.hcaptcha import render_hcaptcha_html
from solver.html_builder import build_config, render_html
from solver.models import SolveResult
from solver.stealth import get_stealth_js
from solver.utils import env_bool

logger = logging.getLogger("solver.engine")

# ─── Timing constants ──────────────────────────────────────────────────────
_POLL_S = max(0.005, int(os.getenv("POLL_MS", "10")) / 1000.0)
_HC_POLL_S = max(0.01, int(os.getenv("HC_POLL_MS", "30")) / 1000.0)
_CLICK_COOLDOWN_S = max(0.2, float(os.getenv("CLICK_COOLDOWN", "0.8")))
_HC_CLICK_COOLDOWN_S = max(0.2, float(os.getenv("HC_CLICK_COOLDOWN", "1.0")))
_MIN_TOKEN_LEN = 20
_CLICK_OFFSET_X = 30
_CLICK_OFFSET_Y = 34

# ─── Warm-up (load api.js once per context) ────────────────────────────────
_WARM_URL = "https://example.com/__warm__"
_WARM_HTML = (
    '<!DOCTYPE html><html><head><meta charset="utf-8"><title>warm</title>'
    '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js'
    '?onload=__tsWarm" async defer></script>'
    '<script>function __tsWarm(){document.title="ready";}</script>'
    '</head><body></body></html>'
)
_WARM_RE = re.compile(r"^https://example\.com/__warm__$")

# ─── Poll expression: DOM attrs (callbacks) first, hidden input second ──────
_POLL_JS = """() => {
    const root = document.documentElement;
    const tok = root.getAttribute('data-ts-token') || '';
    const err = root.getAttribute('data-ts-err') || '';
    let hid = '';
    const inp = document.querySelector('[name=cf-turnstile-response]');
    if (inp && typeof inp.value === 'string') hid = inp.value;
    let box = [0, 0, 0, 0];
    const el = document.querySelector('#cf-turnstile');
    if (el) { const r = el.getBoundingClientRect(); box = [r.x, r.y, r.width, r.height]; }
    return [tok, err, hid, box];
}"""

_HC_POLL_JS = """() => {
    const root = document.documentElement;
    const tok = root.getAttribute('data-hc-token') || '';
    const err = root.getAttribute('data-hc-err') || '';
    let hid = '';
    for (const sel of ["[name='h-captcha-response']", "[name='g-recaptcha-response']"]) {
        const el = document.querySelector(sel);
        if (el && typeof el.value === 'string' && !hid) hid = el.value;
    }
    let box = [0, 0, 0, 0];
    const el = document.querySelector('#h-captcha, .h-captcha, iframe[src*="hcaptcha.com"]');
    if (el) { const r = el.getBoundingClientRect(); box = [r.x, r.y, r.width, r.height]; }
    return [tok, err, hid, box];
}"""


def _cf_ipv4() -> Optional[str]:
    """Resolve challenges.cloudflare.com to IPv4; telemetry hosts lack A records."""
    try:
        infos = socket.getaddrinfo("challenges.cloudflare.com", 443, socket.AF_INET)
        return infos[0][4][0]
    except OSError:
        return None


def _ua_from_version(version: str) -> Tuple[str, Dict[str, Any]]:
    """Build UA string + client-hint metadata matching the real Chrome build."""
    major = (version or "159").split(".", 1)[0]
    ua = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )
    try:
        platform_version = os.uname().release.split("-", 1)[0]
    except Exception:
        platform_version = "6.12.0"
    meta = {
        "brands": [
            {"brand": "Google Chrome", "version": major},
            {"brand": "Not.A/Brand", "version": "99"},
            {"brand": "Chromium", "version": major},
        ],
        "fullVersion": version or f"{major}.0.0.0",
        "fullVersionList": [
            {"brand": "Google Chrome", "version": version or f"{major}.0.0.0"},
            {"brand": "Not.A/Brand", "version": "99.0.0.0"},
            {"brand": "Chromium", "version": version or f"{major}.0.0.0"},
        ],
        "platform": "Linux",
        "architecture": "x86",
        "bitness": "64",
        "platformVersion": platform_version,
        "model": "",
        "mobile": False,
    }
    return ua, meta


@asynccontextmanager
async def _timed_acquire(lock: asyncio.Lock, timeout: float):
    """Acquire a session lock with a hard wait budget; yield whether it landed."""
    acquired = False
    try:
        await asyncio.wait_for(lock.acquire(), timeout=max(0.1, float(timeout)))
        acquired = True
    except asyncio.TimeoutError:
        pass
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()


class _Slot:
    __slots__ = ("idx", "ctx", "page", "solves")

    def __init__(self, idx: int, ctx: BrowserContext, page: Page) -> None:
        self.idx = idx
        self.ctx = ctx
        self.page = page
        self.solves = 0


class AsyncEngine:
    """Single-Chrome async Turnstile solver with pooled warm contexts."""

    def __init__(self) -> None:
        self.headless = env_bool("HEADLESS", True)
        self.pool_size = max(1, int(os.getenv("POOL_SIZE", "3")))  # 3 for 4GB
        self.queue_timeout = float(os.getenv("QUEUE_TIMEOUT", "120"))
        self.timeout = float(os.getenv("SOLVE_TIMEOUT", "30"))
        self.max_retries = max(1, int(os.getenv("MAX_RETRIES", "1")))
        self.recycle_every = max(0, int(os.getenv("RECYCLE_EVERY", "200")))
        self.cfsolve_bin = os.getenv("CFSOLVE_BIN", "").strip()
        self.cfsolve_profile = os.getenv("CFSOLVE_PROFILE", "").strip()
        paths_ok = bool(
            self.cfsolve_bin and self.cfsolve_profile
            and os.path.isfile(self.cfsolve_bin)
            and os.path.isfile(self.cfsolve_profile)
        )
        self.cfsolve_enabled = env_bool("CFSOLVE_ENABLED", paths_ok) and paths_ok
        self.cfsolve_fallback = env_bool("CFSOLVE_FALLBACK", True)
        self.cfsolve_timeout = float(os.getenv("CFSOLVE_TIMEOUT", str(self.timeout)))
        self.cfsolve_retry_s = float(os.getenv("CFSOLVE_RETRY_S", "60"))
        self.cfsolve_concurrency = max(1, int(os.getenv("CFSOLVE_CONCURRENCY", "4")))
        self._cfsolve_sem = asyncio.Semaphore(self.cfsolve_concurrency)
        self._cfsolve_ok = 0
        self._cfsolve_fail = 0
        self._cfsolve_down_until = 0.0
        self._cfsolve_ua = DEFAULT_UA
        if self.cfsolve_enabled:
            try:
                with open(self.cfsolve_profile, "r", encoding="utf-8") as fh:
                    prof = json.load(fh)
                headers = (prof.get("transport") or {}).get("headers") or {}
                for key, value in headers.items():
                    if key.lower() == "user-agent" and isinstance(value, str):
                        self._cfsolve_ua = value
                        break
            except Exception:
                pass
        self.browser_type = (os.getenv("BROWSER_TYPE", "chrome") or "chrome").lower()
        self.browser_path = os.getenv("BROWSER_PATH") or os.getenv("CHROMIUM_PATH")
        self._pw: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._slots: list[_Slot] = []
        self._free: Optional[asyncio.Queue] = None
        self._start_lock = asyncio.Lock()
        self._rebuild_lock = asyncio.Lock()
        self._started = False
        self._ua: str = DEFAULT_UA
        self._meta: Dict[str, Any] = {}
        self._cache = TokenCache()
        self._inflight: Dict[Tuple[Any, ...], asyncio.Future] = {}
        self._dedup_hits = 0
        self._active = 0
        self._last_mem_check = 0.0
        # Cloudflare challenge / work.ink persistent contexts, keyed proxy + UA.
        self._challenge_sessions: Dict[str, Dict[str, Any]] = {}
        self._challenge_sessions_lock = asyncio.Lock()
        self._challenge_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._challenge_max_sessions = max(1, int(os.getenv("CHALLENGE_MAX_SESSIONS", "6")))
        self._challenge_state_dir = os.getenv(
            "CHALLENGE_STATE_DIR", os.path.join(tempfile.gettempdir(), "lucid-challenge-state")
        )

    # ─── Lifecycle ─────────────────────────────────────────────────────────
    async def start(self) -> None:
        if self._started:
            return
        async with self._start_lock:
            if self._started:
                return
            self._pw = await async_playwright().start()
            self._browser = await self._launch()
            version = self._browser.version or "159.0.0.0"
            self._ua, self._meta = _ua_from_version(version)
            self._free = asyncio.Queue()
            # Create slots sequentially to avoid memory spike
            self._slots = []
            for i in range(self.pool_size):
                slot = await self._create_slot(i)
                self._slots.append(slot)
                self._free.put_nowait(slot)
            self._started = True
            logger.info(
                "engine_started pool=%d chrome=%s headless=%s display=%s",
                self.pool_size, version, self.headless, os.getenv("DISPLAY", ""),
            )

    async def stop(self) -> None:
        self._started = False
        await self._drop_challenge_sessions()
        for slot in self._slots:
            try:
                await slot.ctx.close()
            except Exception:
                pass
        self._slots = []
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None

    async def _launch(self) -> Browser:
        assert self._pw is not None
        # Minimal args — the long Botright list breaks Turnstile (600010)
        args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--window-size=1280,800",
            "--disable-blink-features=AutomationControlled",
            # Xvfb has no GPU; without software WebGL the canvas is unavailable
            # and Turnstile's managed challenge never turns green.
            "--enable-unsafe-swiftshader",
            "--use-gl=angle",
            "--use-angle=swiftshader",
        ]
        extra = os.getenv("EXTRA_ARGS", "").strip()
        if extra:
            args.extend(extra.split())
        ip = _cf_ipv4()
        if ip:
            args.append(f"--host-resolver-rules=MAP *.challenges.cloudflare.com {ip}")
        if self.headless:
            args.append("--headless=new")
        opts: Dict[str, Any] = {
            "headless": False,
            "args": args,
            "ignore_default_args": ["--enable-automation"],
        }
        if self.browser_path:
            opts["executable_path"] = self.browser_path
        elif self.browser_type == "chrome":
            opts["channel"] = "chrome"
        elif self.browser_type == "msedge":
            opts["channel"] = "msedge"
        return await self._pw.chromium.launch(**opts)

    async def _ctx_options(self, proxy: Optional[str]) -> Dict[str, Any]:
        opts: Dict[str, Any] = {
            "user_agent": self._ua,
            "locale": "en-US",
            "color_scheme": "dark",
            "ignore_https_errors": True,
            "screen": {"width": 1920, "height": 1080},
            "viewport": {"width": 1280, "height": 800},
        }
        if proxy:
            p = BrowserLauncher.parse_proxy(proxy)
            geo = await asyncio.to_thread(_lookup_proxy_geo, p["server"])
            opts.update(
                proxy=p,
                timezone_id=geo["timezone"],
                geolocation={
                    "latitude": geo["latitude"],
                    "longitude": geo["longitude"],
                    "accuracy": 0.7,
                },
                permissions=["geolocation", "notifications"],
                locale=geo["locale"],
            )
        return opts

    async def _challenge_ctx_options(self, proxy: Optional[str]) -> Dict[str, Any]:
        # Context-level locale emulation (Emulation.setLocaleOverride) is a clear
        # automation signal on Cloudflare managed challenges and traps the widget
        # in an endless clearance loop. Keep challenge contexts native: real
        # browser UA/client hints, default locale, no UA override.
        opts: Dict[str, Any] = {
            "ignore_https_errors": True,
            "viewport": {"width": 1280, "height": 800},
        }
        if proxy:
            p = BrowserLauncher.parse_proxy(proxy)
            geo = await asyncio.to_thread(_lookup_proxy_geo, p["server"])
            opts.update(
                proxy=p,
                timezone_id=geo["timezone"],
                geolocation={
                    "latitude": geo["latitude"],
                    "longitude": geo["longitude"],
                    "accuracy": 0.7,
                },
                permissions=["geolocation", "notifications"],
            )
        return opts

    async def _open_context(self, proxy: Optional[str]) -> Tuple[BrowserContext, Page]:
        if self._browser is None or not self._browser.is_connected():
            raise RuntimeError("browser_disconnected")
        opts = await self._ctx_options(proxy)
        ctx = await self._browser.new_context(**opts)
        await ctx.add_init_script(get_stealth_js())
        page = await ctx.new_page()
        await self._apply_ua_override(ctx, page)
        return ctx, page

    async def _apply_ua_override(self, ctx: BrowserContext, page: Page,
                                 locale: str = "en-US") -> None:
        cdp = None
        try:
            cdp = await ctx.new_cdp_session(page)
            await cdp.send("Emulation.setUserAgentOverride", {
                "userAgent": self._ua,
                "acceptLanguage": locale or "en-US",
                "platform": "Linux x86_64",
                "userAgentMetadata": self._meta,
            })
        except Exception as exc:
            logger.warning("cdp_ua_override_failed: %s", str(exc)[:100])
        finally:
            if cdp is not None:
                try:
                    await cdp.detach()
                except Exception:
                    pass

    async def _create_slot(self, idx: int) -> _Slot:
        ctx, page = await self._open_context(None)
        slot = _Slot(idx, ctx, page)
        await self._warm_slot(slot)
        return slot

    async def _warm_slot(self, slot: _Slot) -> None:
        """Load Cloudflare's api.js once per context so it sits in HTTP cache."""
        try:
            async def _handle(route):
                try:
                    await route.fulfill(
                        body=_WARM_HTML, status=200,
                        content_type="text/html; charset=utf-8",
                    )
                except Exception:
                    pass

            await slot.page.route(_WARM_RE, _handle)
            try:
                await slot.page.goto(_WARM_URL, wait_until="load", timeout=8000)
            finally:
                try:
                    await slot.page.unroute(_WARM_RE, _handle)
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("warm_slot_%d_failed: %s", slot.idx, str(exc)[:80])

    async def _reset_slot(self, slot: _Slot) -> None:
        if self._browser is None or not self._browser.is_connected():
            await self._rebuild()
            return
        try:
            await slot.ctx.close()
        except Exception:
            pass
        ctx, page = await self._open_context(None)
        slot.ctx, slot.page = ctx, page
        slot.solves = 0
        await self._warm_slot(slot)

    async def _rebuild(self) -> None:
        """Relaunch Chrome after a crash, reusing slot objects."""
        async with self._rebuild_lock:
            if self._browser is not None and self._browser.is_connected():
                return
            logger.warning("engine_rebuild browser crashed")
            await self._drop_challenge_sessions()
            for slot in self._slots:
                try:
                    await slot.ctx.close()
                except Exception:
                    pass
            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass
            if self._pw is not None:
                try:
                    await self._pw.stop()
                except Exception:
                    pass
            self._pw = await async_playwright().start()
            self._browser = await self._launch()
            version = self._browser.version or "159.0.0.0"
            self._ua, self._meta = _ua_from_version(version)
            for slot in self._slots:
                ctx, page = await self._open_context(None)
                slot.ctx, slot.page = ctx, page
                slot.solves = 0
                await self._warm_slot(slot)

    # ─── Request-based solver (cfsolve) ───────────────────────────────────
    async def _solve_cfsolve(
        self,
        url: str,
        sitekey: str,
        proxy: Optional[str],
        action: Optional[str],
        cdata: Optional[str],
    ) -> Optional[str]:
        outdir = tempfile.mkdtemp(prefix="cfsolve-")
        cmd = [
            self.cfsolve_bin,
            "--page", url,
            outdir,
            "--solve",
            "--fingerprint", self.cfsolve_profile,
            "--sitekey", sitekey,
            "--blank-page",
        ]
        if action:
            cmd.extend(["--action", action])
        if cdata:
            cmd.extend(["--cdata", cdata])
        proxy_arg = ""
        if proxy:
            p = BrowserLauncher.parse_proxy(proxy)
            server = p.get("server", "")
            if "://" not in server:
                raise RuntimeError("invalid proxy")
            scheme, rest = server.split("://", 1)
            user = p.get("username")
            pw = p.get("password")
            auth = ""
            if user:
                auth = quote(user, safe="")
                if pw:
                    auth += ":" + quote(pw, safe="")
                auth += "@"
            proxy_arg = f"{scheme}://{auth}{rest}"
            cmd.extend(["--proxy", proxy_arg])
        try:
            async with self._cfsolve_sem:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, stderr = await asyncio.wait_for(
                        proc.communicate(), timeout=self.cfsolve_timeout,
                    )
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        await proc.wait()
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"cfsolve_timeout after {self.cfsolve_timeout:.1f}s"
                    )
            if proc.returncode != 0:
                err = stderr.decode("utf-8", errors="replace").strip()
                if proxy:
                    err = err.replace(proxy, "<proxy>")
                if proxy_arg:
                    err = err.replace(proxy_arg, "<proxy>")
                lines = [line for line in err.splitlines() if line.strip()]
                detail = lines[-1] if lines else f"exit {proc.returncode}"
                raise RuntimeError(detail[:160])
            token = stdout.decode("utf-8", errors="replace").strip()
            if len(token) <= _MIN_TOKEN_LEN:
                raise RuntimeError("cfsolve_token_empty")
            return token
        finally:
            shutil.rmtree(outdir, ignore_errors=True)

    # ─── Turnstile solve ───────────────────────────────────────────────────
    async def solve(
        self,
        url: str,
        sitekey: str,
        proxy: Optional[str] = None,
        widget_type: str = "managed",
        action: Optional[str] = None,
        cdata: Optional[str] = None,
        theme: str = "auto",
        size: str = "normal",
        language: str = "auto",
        appearance: Optional[str] = None,
        execution: Optional[str] = None,
    ) -> Dict[str, Any]:
        if widget_type not in WIDGET_TYPES:
            raise ValueError(f"widget_type must be one of {WIDGET_TYPES}")
        if not sitekey:
            raise ValueError("sitekey is required")
        if not url:
            raise ValueError("url is required")

        cached = self._cache.get(sitekey, url, widget_type, action, cdata)
        if cached:
            logger.info("cache_hit sitekey=%s", sitekey[:10] + "...")
            return {
                "token": cached.token,
                "elapsed_ms": 0,
                "useragent": cached.useragent,
                "status": "success",
                "attempts": 0,
                "widget_type": widget_type,
                "cached": True,
                "solver": "cache",
            }

        started = time.monotonic()
        flight_key = self._cache.key(sitekey, url, widget_type, action, cdata)
        leader = self._inflight.get(flight_key)
        if leader is not None:
            try:
                shared = await asyncio.shield(leader)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("dedup_wait_failed: %s", str(exc)[:100])
                shared = None
            if shared is not None:
                out = dict(shared)
                out["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                if out.get("status") == "success":
                    out["cached"] = True
                    out["attempts"] = 0
                self._dedup_hits += 1
                logger.info(
                    "dedup_hit sitekey=%s status=%s",
                    sitekey[:10] + "...", out.get("status"),
                )
                return out

        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._inflight[flight_key] = fut
        try:
            result = await self._solve_uncached(
                url=url, sitekey=sitekey, proxy=proxy,
                widget_type=widget_type, action=action, cdata=cdata,
                theme=theme, size=size, language=language,
                appearance=appearance, execution=execution,
                started=started,
            )
        except BaseException as exc:
            if not fut.done():
                fut.set_result({
                    "token": None,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "useragent": self._ua,
                    "status": "failed",
                    "attempts": 0,
                    "proxy_used": proxy,
                    "widget_type": widget_type,
                    "error": f"{type(exc).__name__}: {exc}",
                })
            raise
        finally:
            if self._inflight.get(flight_key) is fut:
                del self._inflight[flight_key]
        if not fut.done():
            fut.set_result(result)
        return result

    async def _solve_uncached(
        self,
        url: str,
        sitekey: str,
        proxy: Optional[str],
        widget_type: str,
        action: Optional[str],
        cdata: Optional[str],
        theme: str,
        size: str,
        language: str,
        appearance: Optional[str],
        execution: Optional[str],
        started: float,
    ) -> Dict[str, Any]:
        if self.cfsolve_enabled and time.monotonic() >= self._cfsolve_down_until:
            try:
                token = await self._solve_cfsolve(
                    url, sitekey, proxy, action, cdata,
                )
            except Exception as exc:
                self._cfsolve_fail += 1
                self._cfsolve_down_until = time.monotonic() + self.cfsolve_retry_s
                logger.warning("cfsolve_failed: %s", str(exc)[:160])
                if not self.cfsolve_fallback:
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    return SolveResult(
                        token=None,
                        elapsed_ms=elapsed_ms,
                        useragent=self._cfsolve_ua,
                        status="failed",
                        attempts=1,
                        proxy_used=proxy,
                        widget_type=widget_type,
                        error=f"cfsolve: {str(exc)[:120]}",
                        extra={"solver": "cfsolve"},
                    ).to_dict()
            else:
                if token:
                    self._cfsolve_ok += 1
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    logger.info(
                        "cfsolve_success elapsed_ms=%d", elapsed_ms,
                    )
                    result = SolveResult(
                        token=token,
                        elapsed_ms=elapsed_ms,
                        useragent=self._cfsolve_ua,
                        status="success",
                        attempts=1,
                        proxy_used=proxy,
                        widget_type=widget_type,
                        extra={"solver": "cfsolve"},
                    ).to_dict()
                    self._cache.put(
                        sitekey, url, widget_type, token, self._cfsolve_ua,
                        elapsed_ms, action, cdata,
                    )
                    return result

        if not self._started:
            await self.start()
        assert self._free is not None
        try:
            slot = await asyncio.wait_for(self._free.get(), timeout=self.queue_timeout)
        except asyncio.TimeoutError:
            return SolveResult(
                token=None,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                useragent=None,
                status="failed",
                attempts=0,
                proxy_used=proxy,
                widget_type=widget_type,
                error=f"queue_timeout: no browser available within {self.queue_timeout:.0f}s",
            ).to_dict()

        last_error: Optional[str] = None
        last_ua: Optional[str] = None
        self._active += 1
        try:
            for attempt in range(1, self.max_retries + 1):
                try:
                    token, ua = await self._solve_once(
                        slot, url, sitekey, proxy, widget_type, action, cdata,
                        theme, size, language, appearance, execution,
                    )
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    slot.solves += 1
                    logger.info(
                        "solve_success attempt=%d elapsed_ms=%d", attempt, elapsed_ms,
                    )
                    result = SolveResult(
                        token=token,
                        elapsed_ms=elapsed_ms,
                        useragent=ua,
                        status="success",
                        attempts=attempt,
                        proxy_used=proxy,
                        widget_type=widget_type,
                        extra={"solver": "browser"},
                    ).to_dict()
                    self._cache.put(
                        sitekey, url, widget_type, token, ua, elapsed_ms,
                        action, cdata,
                    )
                    return result
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    last_ua = self._ua
                    logger.warning(
                        "solve_attempt_failed %d error=%s",
                        attempt, last_error[:100],
                    )
                    if not proxy:
                        try:
                            await self._reset_slot(slot)
                        except Exception as reset_exc:
                            logger.warning("slot_reset_failed: %s", str(reset_exc)[:100])
                            break
                    if attempt < self.max_retries:
                        await asyncio.sleep(0.1 * attempt)
        finally:
            if self.recycle_every and slot.solves >= self.recycle_every:
                try:
                    await self._reset_slot(slot)
                except Exception as recycle_exc:
                    logger.warning(
                        "slot_recycle_failed: %s", str(recycle_exc)[:100],
                    )
            self._active -= 1
            assert self._free is not None
            self._free.put_nowait(slot)

        elapsed_ms = int((time.monotonic() - started) * 1000)
        logger.error("solve_failed elapsed_ms=%d error=%s", elapsed_ms, last_error)
        return SolveResult(
            token=None,
            elapsed_ms=elapsed_ms,
            useragent=last_ua,
            status="failed",
            attempts=self.max_retries,
            error=last_error,
            proxy_used=proxy,
            widget_type=widget_type,
        ).to_dict()

    async def _solve_once(
        self, slot: _Slot, url: str, sitekey: str, proxy: Optional[str],
        widget_type: str, action: Optional[str], cdata: Optional[str],
        theme: str, size: str, language: str, appearance: Optional[str],
        execution: Optional[str],
    ) -> Tuple[str, str]:
        config = build_config(
            sitekey=sitekey, widget_type=widget_type, action=action,
            cdata=cdata, theme=theme, size=size, language=language,
            appearance=appearance, execution=execution,
        )
        html = render_html(config)
        t0 = time.monotonic()

        ephemeral: Optional[BrowserContext] = None
        if proxy:
            ctx, page = await self._open_context(proxy)
            ephemeral = ctx
        else:
            page = slot.page

        pattern = re.compile(
            r"^" + re.escape(url.rstrip("/")) + r"/?(?:\?.*)?$"
        )

        async def _fulfill(route):
            try:
                await route.fulfill(
                    body=html, status=200,
                    content_type="text/html; charset=utf-8",
                )
            except Exception:
                pass

        try:
            await page.route(pattern, _fulfill)
            await page.goto(
                url, wait_until="commit",
                timeout=max(1.0, self.timeout) * 1000,
            )
            t_goto = time.monotonic()
            token = await self._poll_token(page, widget_type, self.timeout)
            t_token = time.monotonic()
            logger.info(
                "solve_timing goto=%dms token=%dms total=%dms",
                int((t_goto - t0) * 1000),
                int((t_token - t_goto) * 1000),
                int((t_token - t0) * 1000),
            )
            if not token:
                raise RuntimeError("token_empty_after_wait")
            return token, self._ua
        finally:
            try:
                await page.unroute(pattern, _fulfill)
            except Exception:
                pass
            if ephemeral is not None:
                try:
                    await ephemeral.close()
                except Exception:
                    pass

    async def _poll_token(self, page: Page, widget_type: str,
                          timeout: float) -> Optional[str]:
        deadline = time.monotonic() + timeout
        last_click = 0.0
        clicked_once = False
        while time.monotonic() < deadline:
            try:
                state = await page.evaluate(_POLL_JS)
            except Exception:
                state = None
            if state:
                tok, err, hidden, box = state
                token = tok if (tok and len(tok) > _MIN_TOKEN_LEN) else ""
                if not token and hidden and len(hidden) > _MIN_TOKEN_LEN:
                    token = hidden
                if token:
                    return token
                if err:
                    raise RuntimeError(f"turnstile_error: {err}")
                # Click IMMEDIATELY when widget box appears (h > 20)
                if (
                    widget_type != "invisible"
                    and not clicked_once
                    and box[3] > 20
                ):
                    x, y, w, h = box
                    if w > 15 and h > 15:
                        try:
                            cx = x + _CLICK_OFFSET_X
                            cy = y + _CLICK_OFFSET_Y
                            await page.mouse.move(cx, cy)
                            await page.mouse.click(cx, cy)
                        except Exception:
                            pass
                        clicked_once = True
                        last_click = time.monotonic()
                # Re-click periodically if no token yet
                elif (
                    widget_type != "invisible"
                    and clicked_once
                    and (time.monotonic() - last_click) > _CLICK_COOLDOWN_S
                ):
                    x, y, w, h = box
                    if w > 15 and h > 15:
                        try:
                            cx = x + _CLICK_OFFSET_X
                            cy = y + _CLICK_OFFSET_Y
                            await page.mouse.move(cx, cy)
                            await page.mouse.click(cx, cy)
                        except Exception:
                            pass
                        last_click = time.monotonic()
            await asyncio.sleep(_POLL_S)
        return None

    # ─── Cloudflare managed challenge (cf_clearance cookie) ────────────────
    async def _drop_challenge_sessions(self) -> None:
        try:
            async with self._challenge_sessions_lock:
                sessions = list(self._challenge_sessions.values())
                self._challenge_sessions.clear()
        except Exception:
            sessions = []
        for sess in sessions:
            try:
                await sess["ctx"].close()
            except Exception:
                pass

    async def _evict_challenge_session_locked(self) -> None:
        while len(self._challenge_sessions) >= self._challenge_max_sessions:
            candidates = [
                s for s in self._challenge_sessions.values()
                if not s["lock"].locked()
            ]
            if not candidates:
                return
            victim = min(candidates, key=lambda s: s["last_used"])
            key = victim["key"]
            self._challenge_sessions.pop(key, None)
            try:
                await victim["ctx"].close()
            except Exception:
                pass

    async def _get_challenge_session(self, proxy: Optional[str]) -> Dict[str, Any]:
        key = f"{proxy or 'direct'}|{self._ua}"
        async with self._challenge_sessions_lock:
            sess = self._challenge_sessions.get(key)
            if sess is not None:
                try:
                    _ = sess["ctx"].pages
                    sess["last_used"] = time.monotonic()
                    return sess
                except Exception:
                    self._challenge_sessions.pop(key, None)
        if self._browser is None or not self._browser.is_connected():
            await self._rebuild()
        async with self._challenge_sessions_lock:
            sess = self._challenge_sessions.get(key)
            if sess is not None:
                sess["last_used"] = time.monotonic()
                return sess
            await self._evict_challenge_session_locked()
            if self._browser is None or not self._browser.is_connected():
                raise RuntimeError("browser_disconnected")
            # Native headless Chrome UA/client hints stay perfectly consistent;
            # challenge contexts must not emulate locale or UA.
            opts = await self._challenge_ctx_options(proxy)
            digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]
            state_path = os.path.join(self._challenge_state_dir, f"{digest}.json")
            if os.path.isfile(state_path):
                opts["storage_state"] = state_path
            try:
                ctx = await self._browser.new_context(**opts)
            except Exception:
                opts.pop("storage_state", None)
                ctx = await self._browser.new_context(**opts)
            sess = {
                "key": key,
                "ctx": ctx,
                "lock": asyncio.Lock(),
                "last_used": time.monotonic(),
                "state_path": state_path,
            }
            self._challenge_sessions[key] = sess
            return sess

    async def _save_challenge_state(self, sess: Dict[str, Any]) -> None:
        try:
            os.makedirs(self._challenge_state_dir, exist_ok=True)
            path = sess["state_path"]
            await sess["ctx"].storage_state(path=path)
            try:
                os.chmod(path, 0o600)
            except Exception:
                pass
        except Exception:
            pass

    def _cached_clearance(self, sess: Dict[str, Any], host: str) -> Optional[list]:
        key = (sess["key"], (host or "").lower())
        rec = self._challenge_cache.get(key)
        if rec and float(rec.get("expires", 0)) > time.time():
            return rec.get("cookies")
        if rec:
            self._challenge_cache.pop(key, None)
        return None

    def _remember_clearance(self, sess: Dict[str, Any], cookies: list, host: str) -> None:
        host = (host or "").lower()
        clearance = cf_clearance_value(cookies, host)
        if not clearance:
            return
        expiry = time.time() + 1800.0
        for c in cookies:
            if c.get("name") == "cf_clearance":
                try:
                    exp = float(c.get("expires") or 0)
                except Exception:
                    exp = 0
                if exp > time.time():
                    expiry = exp
                break
        self._challenge_cache[(sess["key"], host)] = {
            "expires": expiry,
            "cookies": list(cookies),
        }

    async def _read_browser_identity(self, page: Any) -> Tuple[str, Dict[str, str]]:
        ua = self._ua
        meta = dict(self._meta)
        js = """async () => {
            const d = navigator.userAgentData;
            const out = { ua: navigator.userAgent };
            if (d) {
                out.brands = d.brands; out.mobile = d.mobile; out.platform = d.platform;
                try {
                    const h = await d.getHighEntropyValues([
                        "architecture", "bitness", "brands", "fullVersionList",
                        "mobile", "model", "platform", "platformVersion",
                        "uaFullVersion", "fullVersion", "wow64"
                    ]);
                    Object.assign(out, h);
                } catch (e) {}
            }
            return out;
        }"""
        try:
            data = await page.evaluate(js)
        except Exception:
            data = None
        if isinstance(data, dict):
            if isinstance(data.get("ua"), str) and data["ua"]:
                ua = data["ua"]
            for field in (
                "brands", "fullVersionList", "platformVersion", "architecture",
                "bitness", "model", "mobile", "fullVersion", "platform",
            ):
                if field in data and data[field] not in (None, "", []):
                    meta[field] = data[field]
        return ua, client_hints(meta)

    async def _session_material(
        self, page: Any, ctx: BrowserContext, target_url: str,
        proxy: Optional[str], elapsed_ms: int, cached: bool,
    ) -> Dict[str, Any]:
        cookies = await ctx.cookies()
        host = urlparse(target_url).hostname or ""
        ua, hints = await self._read_browser_identity(page)
        return {
            "cookies": cookie_strings(cookies, host),
            "cookieObjects": cookie_objects(cookies),
            "cf_clearance": cf_clearance_value(cookies, host),
            "userAgent": ua,
            "clientHints": hints,
            "proxy": proxy,
            "cached": cached,
            "elapsedMs": elapsed_ms,
            "elapsed_ms": elapsed_ms,
        }

    async def challenge(self, url: str, proxy: Optional[str] = None,
                        timeout: float = 30) -> Dict[str, Any]:
        if not self._started:
            await self.start()
        started = time.monotonic()
        host = urlparse(url).hostname or ""
        try:
            sess = await self._get_challenge_session(proxy)
        except Exception as exc:
            return {
                "ok": False, "status": "failed", "error": "session_init_failed",
                "detail": redact_proxy(str(exc), proxy)[:240],
                "url": url, "finalUrl": url, "cookies": [], "cookieObjects": [],
                "cf_clearance": "", "userAgent": self._ua,
                "clientHints": client_hints(self._meta), "proxy": proxy,
                "html": "", "elapsedMs": int((time.monotonic() - started) * 1000),
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        self._active += 1
        try:
            wait_budget = max(1.0, float(timeout) - (time.monotonic() - started))
            async with _timed_acquire(sess["lock"], wait_budget) as acquired:
                if not acquired:
                    elapsed = int((time.monotonic() - started) * 1000)
                    logger.warning(
                        "challenge_failed host=%s error=challenge_queue_timeout elapsed_ms=%d",
                        host, elapsed,
                    )
                    return {
                        "ok": False, "status": "failed",
                        "error": "challenge_queue_timeout",
                        "detail": (
                            f"waited {elapsed}ms for the shared challenge session; "
                            "another challenge/workink request is still running"
                        ),
                        "url": url, "finalUrl": url,
                        "cookies": [], "cookieObjects": [], "cf_clearance": "",
                        "userAgent": self._ua,
                        "clientHints": client_hints(self._meta),
                        "proxy": proxy, "html": "",
                        "elapsedMs": elapsed, "elapsed_ms": elapsed,
                        "widget_type": "cloudflare",
                    }
                ctx = sess["ctx"]
                cached_cookies = self._cached_clearance(sess, host)
                if cached_cookies:
                    try:
                        await ctx.add_cookies(cached_cookies)
                    except Exception:
                        pass
                try:
                    pre_cookies = await ctx.cookies()
                    pre_clear = bool(cf_clearance_value(pre_cookies, host))
                except Exception:
                    pre_clear = False
                cached_hit = bool(cached_cookies) or pre_clear
                page = None
                tracker = PageTracker(url)
                try:
                    page = await ctx.new_page()
                    tracker.attach(page)
                    remaining = max(1.0, float(timeout) - (time.monotonic() - started))
                    ch = await clear_cloudflare_challenge(
                        page, url, remaining, tracker,
                        cached_cookies=cached_cookies,
                    )
                    cookies = await ctx.cookies()
                    clearance = cf_clearance_value(cookies, host)
                    saw_challenge = any(
                        str(d.get("cf_mitigated") or "").lower() == "challenge"
                        or int(d.get("status") or 0) in (403, 503)
                        for d in tracker.doc_responses
                    )
                    cleared = bool(ch.get("cleared"))
                    error = ch.get("error") or ""
                    detail = ch.get("detail") or ""
                    if cleared and saw_challenge and not clearance:
                        cleared = False
                        error = "missing_clearance"
                        detail = (
                            f"page returned HTTP {ch.get('http_status')} but "
                            "cf_clearance cookie is absent"
                        )
                    if cleared and clearance:
                        self._remember_clearance(sess, cookies, host)
                        await self._save_challenge_state(sess)
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    if page is not None:
                        material = await self._session_material(
                            page, ctx, ch.get("final_url") or url, proxy,
                            elapsed_ms, cached_hit,
                        )
                    else:
                        material = {
                            "cookies": cookie_strings(cookies, host),
                            "cookieObjects": cookie_objects(cookies),
                            "cf_clearance": clearance,
                            "userAgent": self._ua,
                            "clientHints": client_hints(self._meta),
                            "proxy": proxy, "cached": cached_hit,
                            "elapsedMs": elapsed_ms, "elapsed_ms": elapsed_ms,
                        }
                    final_url = ch.get("final_url") or url
                    payload: Dict[str, Any] = {
                        "ok": cleared,
                        "status": "success" if cleared else "failed",
                        "error": None if cleared else (error or "challenge_failed"),
                        "detail": detail,
                        "url": final_url,
                        "finalUrl": final_url,
                        "title": ch.get("title", ""),
                        "html": ch.get("html", ""),
                        "httpStatus": ch.get("http_status", 0),
                        "cfMitigated": ch.get("cf_mitigated", ""),
                        "clicks": ch.get("clicks", 0),
                        "loops": ch.get("loops", 0),
                        "netErrors": tracker.errors[:10],
                        "widget_type": "cloudflare",
                    }
                    payload.update(material)
                    if cleared:
                        logger.info(
                            "challenge_success host=%s elapsed_ms=%d cached=%s clicks=%d",
                            host, elapsed_ms, cached_hit, ch.get("clicks", 0),
                        )
                    else:
                        logger.warning(
                            "challenge_failed host=%s error=%s detail=%s",
                            host, error, redact_proxy(detail, proxy)[:240],
                        )
                    return payload
                finally:
                    if page is not None:
                        tracker.detach(page)
                        try:
                            await page.close()
                        except Exception:
                            pass
        finally:
            self._active -= 1

    async def workink(self, url: str, proxy: Optional[str] = None,
                      timeout: float = 90,
                      customer_token: Optional[str] = None) -> Dict[str, Any]:
        """Clear Cloudflare, then drive work.ink's own protocol to s_lkds.url."""
        if not self._started:
            await self.start()
        started = time.monotonic()
        host = urlparse(url).hostname or ""
        timeout = max(5.0, float(timeout or 90))
        try:
            sess = await self._get_challenge_session(proxy)
        except Exception as exc:
            return {
                "ok": False, "status": "failed", "error": "session_init_failed",
                "detail": redact_proxy(str(exc), proxy)[:240],
                "url": url, "finalUrl": url, "destination": None,
                "verdict": {"unlocked": False, "destination": None,
                            "reason": "session_init_failed"},
                "cookies": [], "cookieObjects": [], "cf_clearance": "",
                "userAgent": self._ua, "clientHints": client_hints(self._meta),
                "proxy": proxy, "html": "",
                "elapsedMs": int((time.monotonic() - started) * 1000),
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        self._active += 1
        try:
            wait_budget = max(1.0, timeout - (time.monotonic() - started))
            async with _timed_acquire(sess["lock"], wait_budget) as acquired:
                if not acquired:
                    elapsed = int((time.monotonic() - started) * 1000)
                    logger.warning(
                        "workink_failed host=%s reason=challenge_queue_timeout elapsed_ms=%d",
                        host, elapsed,
                    )
                    return {
                        "ok": False, "status": "failed",
                        "error": "challenge_queue_timeout",
                        "detail": (
                            f"waited {elapsed}ms for the shared challenge session; "
                            "another challenge/workink request is still running"
                        ),
                        "url": url, "finalUrl": url, "destination": None,
                        "verdict": {
                            "unlocked": False, "destination": None,
                            "reason": "challenge_queue_timeout",
                        },
                        "cookies": [], "cookieObjects": [], "cf_clearance": "",
                        "userAgent": self._ua,
                        "clientHints": client_hints(self._meta),
                        "proxy": proxy, "html": "",
                        "elapsedMs": elapsed, "elapsed_ms": elapsed,
                        "widget_type": "workink",
                    }
                ctx = sess["ctx"]
                cached_cookies = self._cached_clearance(sess, host)
                if cached_cookies:
                    try:
                        await ctx.add_cookies(cached_cookies)
                    except Exception:
                        pass
                try:
                    pre_cookies = await ctx.cookies()
                    pre_clear = bool(cf_clearance_value(pre_cookies, host))
                except Exception:
                    pre_clear = False
                cached_hit = bool(cached_cookies) or pre_clear
                page = None
                tracker = PageTracker(url)
                ws_session = WorkInkSession()
                try:
                    page = await ctx.new_page()
                    tracker.attach(page)
                    ws_session.attach(page)
                    challenge_budget = min(
                        max(1.0, timeout - (time.monotonic() - started)), 45.0,
                    )
                    ch = await clear_cloudflare_challenge(
                        page, url, challenge_budget, tracker,
                        cached_cookies=cached_cookies,
                    )
                    cookies = await ctx.cookies()
                    clearance = cf_clearance_value(cookies, host)
                    saw_challenge = any(
                        str(d.get("cf_mitigated") or "").lower() == "challenge"
                        or int(d.get("status") or 0) in (403, 503)
                        for d in tracker.doc_responses
                    )
                    cleared = bool(ch.get("cleared"))
                    error = ch.get("error") or ""
                    detail = ch.get("detail") or ""
                    if cleared and saw_challenge and not clearance:
                        cleared = False
                        error = "missing_clearance"
                        detail = (
                            f"page returned HTTP {ch.get('http_status')} but "
                            "cf_clearance cookie is absent"
                        )
                    if cleared and clearance:
                        self._remember_clearance(sess, cookies, host)
                        await self._save_challenge_state(sess)
                    app_html = ch.get("html", "")
                    final_url = ch.get("final_url") or url
                    drive: Dict[str, Any] = {}
                    elapsed_challenge_ms = int((time.monotonic() - started) * 1000)
                    if cleared:
                        if customer_token:
                            try:
                                injected = await page.evaluate(
                                    "(t) => { try { localStorage.setItem('customerToken', t); return true; } catch (e) { return false; } }",
                                    str(customer_token),
                                )
                            except Exception:
                                injected = False
                            if injected:
                                reload_budget = min(
                                    20.0,
                                    max(3.0, timeout - (time.monotonic() - started)),
                                )
                                try:
                                    await page.reload(
                                        wait_until="domcontentloaded",
                                        timeout=int(reload_budget * 1000),
                                    )
                                except Exception:
                                    pass
                        remaining = max(1.0, timeout - (time.monotonic() - started))
                        drive = await drive_workink(
                            page, remaining, tracker, ws_session,
                        )
                        app_html = drive.get("html") or app_html
                        final_url = drive.get("final_url") or final_url
                    cookies = await ctx.cookies()
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    material = await self._session_material(
                        page, ctx, final_url or url, proxy, elapsed_ms, cached_hit,
                    )
                    destination = drive.get("destination")
                    ok = bool(cleared and destination)
                    if not cleared:
                        reason = error or "challenge_failed"
                    elif not destination:
                        reason = drive.get("error") or "workink_timeout"
                        detail = drive.get("detail") or detail
                    else:
                        reason = "unlocked"
                    payload: Dict[str, Any] = {
                        "ok": ok,
                        "status": "success" if ok else "failed",
                        "error": None if ok else reason,
                        "detail": detail if not ok else "",
                        "url": final_url or url,
                        "finalUrl": final_url or url,
                        "title": ch.get("title", ""),
                        "html": app_html,
                        "httpStatus": ch.get("http_status", 0),
                        "cfMitigated": ch.get("cf_mitigated", ""),
                        "destination": destination,
                        "verdict": {
                            "unlocked": ok,
                            "destination": destination,
                            "reason": reason,
                            "gates": ws_session.gates[:40],
                            "authRequired": bool(drive.get("authRequired", False)),
                        },
                        "ws": drive.get("ws") or ws_session.summary(),
                        "clicks": int(ch.get("clicks", 0)) + int(drive.get("clicks", 0)),
                        "dataRequests": [
                            item.get("url", "") for item in tracker.data_json[-8:]
                        ],
                        "netErrors": tracker.errors[:10],
                        "challengeElapsedMs": elapsed_challenge_ms,
                        "widget_type": "workink",
                    }
                    payload.update(material)
                    if ok:
                        logger.info(
                            "workink_success host=%s elapsed_ms=%d destination=%s",
                            host, elapsed_ms, str(destination)[:120],
                        )
                    else:
                        logger.warning(
                            "workink_failed host=%s reason=%s detail=%s elapsed_ms=%d",
                            host, reason, redact_proxy(detail, proxy)[:200], elapsed_ms,
                        )
                    return payload
                finally:
                    if page is not None:
                        ws_session.detach(page)
                        tracker.detach(page)
                        try:
                            await page.close()
                        except Exception:
                            pass
        finally:
            self._active -= 1

    # ─── hCaptcha ──────────────────────────────────────────────────────────
    async def hsolve(self, url: str, sitekey: str, proxy: Optional[str] = None,
                     theme: str = "light", size: str = "normal") -> Dict[str, Any]:
        if not sitekey:
            raise ValueError("sitekey is required")
        if not url:
            raise ValueError("url is required")

        cached = self._cache.get(sitekey, url, "hcaptcha")
        if cached:
            return {
                "token": cached.token,
                "elapsed_ms": 0,
                "useragent": cached.useragent,
                "status": "success",
                "attempts": 0,
                "captcha_type": "hcaptcha",
                "cached": True,
            }

        if os.getenv("GEMINI_API_KEY"):
            from solver.hcaptcha_ai import solve_hcaptcha_with_ai
            result = await asyncio.to_thread(
                solve_hcaptcha_with_ai, url, sitekey,
                proxy=proxy, timeout=60,
            )
            if result.get("status") == "success" and result.get("token"):
                self._cache.put(
                    sitekey, url, "hcaptcha", result["token"],
                    result.get("useragent", ""), result.get("elapsed_ms", 0),
                )
            return result

        if not self._started:
            await self.start()
        assert self._free is not None
        started = time.monotonic()
        flight_key = self._cache.key(sitekey, url, "hcaptcha")
        leader = self._inflight.get(flight_key)
        if leader is not None:
            try:
                shared = await asyncio.shield(leader)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("hc_dedup_wait_failed: %s", str(exc)[:100])
                shared = None
            if shared is not None:
                out = dict(shared)
                out["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                if out.get("status") == "success":
                    out["cached"] = True
                    out["attempts"] = 0
                self._dedup_hits += 1
                logger.info("hc_dedup_hit sitekey=%s", sitekey[:10] + "...")
                return out

        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._inflight[flight_key] = fut
        try:
            result = await self._hsolve_uncached(
                url=url, sitekey=sitekey, proxy=proxy,
                theme=theme, size=size, started=started,
            )
        except BaseException as exc:
            if not fut.done():
                fut.set_result({
                    "token": None,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "useragent": self._ua,
                    "status": "failed",
                    "attempts": 0,
                    "captcha_type": "hcaptcha",
                    "error": f"{type(exc).__name__}: {exc}",
                })
            raise
        finally:
            if self._inflight.get(flight_key) is fut:
                del self._inflight[flight_key]
        if not fut.done():
            fut.set_result(result)
        return result

    async def _hsolve_uncached(
        self,
        url: str,
        sitekey: str,
        proxy: Optional[str],
        theme: str,
        size: str,
        started: float,
    ) -> Dict[str, Any]:
        assert self._free is not None
        try:
            slot = await asyncio.wait_for(self._free.get(), timeout=self.queue_timeout)
        except asyncio.TimeoutError:
            return {"status": "failed", "error": "queue_timeout",
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "captcha_type": "hcaptcha"}

        last_error: Optional[str] = None
        self._active += 1
        try:
            for attempt in range(1, self.max_retries + 1):
                ephemeral: Optional[BrowserContext] = None
                try:
                    if proxy:
                        ctx, page = await self._open_context(proxy)
                        ephemeral = ctx
                    else:
                        page = slot.page
                    html = render_hcaptcha_html(sitekey, theme=theme, size=size)
                    pattern = re.compile(
                        r"^" + re.escape(url.rstrip("/")) + r"/?(?:\?.*)?$"
                    )

                    async def _fulfill(route):
                        try:
                            await route.fulfill(
                                body=html, status=200,
                                content_type="text/html; charset=utf-8",
                            )
                        except Exception:
                            pass

                    await page.route(pattern, _fulfill)
                    try:
                        await page.goto(
                            url, wait_until="commit",
                            timeout=max(1.0, self.timeout) * 1000,
                        )
                        token = await self._poll_hcaptcha(page, self.timeout)
                        if not token:
                            raise RuntimeError("hcaptcha_token_empty_after_wait")
                    finally:
                        try:
                            await page.unroute(pattern, _fulfill)
                        except Exception:
                            pass
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    result = {
                        "token": token,
                        "elapsed_ms": elapsed_ms,
                        "useragent": self._ua,
                        "status": "success",
                        "attempts": attempt,
                        "captcha_type": "hcaptcha",
                        "proxy_used": proxy,
                    }
                    self._cache.put(
                        sitekey, url, "hcaptcha", token, self._ua, elapsed_ms,
                    )
                    return result
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    logger.warning(
                        "hsolve_attempt_failed %d error=%s",
                        attempt, last_error[:100],
                    )
                    if not proxy:
                        try:
                            await self._reset_slot(slot)
                        except Exception:
                            break
                    if attempt < self.max_retries:
                        await asyncio.sleep(0.1 * attempt)
                finally:
                    if ephemeral is not None:
                        try:
                            await ephemeral.close()
                        except Exception:
                            pass
        finally:
            self._active -= 1
            assert self._free is not None
            self._free.put_nowait(slot)

        return {
            "token": None,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "useragent": self._ua,
            "status": "failed",
            "attempts": self.max_retries,
            "captcha_type": "hcaptcha",
            "error": last_error,
            "proxy_used": proxy,
        }

    async def _poll_hcaptcha(self, page: Page, timeout: float) -> Optional[str]:
        deadline = time.monotonic() + timeout
        last_click = 0.0
        clicked_once = False
        while time.monotonic() < deadline:
            try:
                state = await page.evaluate(_HC_POLL_JS)
            except Exception:
                state = None
            if state:
                tok, err, hidden, box = state
                token = tok if (tok and len(tok) > _MIN_TOKEN_LEN) else ""
                if not token and hidden and len(hidden) > _MIN_TOKEN_LEN:
                    token = hidden
                if token:
                    return token
                if err:
                    raise RuntimeError(f"hcaptcha_error: {err}")
                if not clicked_once and box[3] > 20:
                    x, y, w, h = box
                    if w > 15 and h > 15:
                        try:
                            cx = x + 30
                            cy = y + 34
                            await page.mouse.move(cx, cy)
                            await page.mouse.click(cx, cy)
                        except Exception:
                            pass
                        clicked_once = True
                        last_click = time.monotonic()
                elif clicked_once and (time.monotonic() - last_click) > _HC_CLICK_COOLDOWN_S:
                    x, y, w, h = box
                    if w > 15 and h > 15:
                        try:
                            cx = x + 30
                            cy = y + 34
                            await page.mouse.move(cx, cy)
                            await page.mouse.click(cx, cy)
                        except Exception:
                            pass
                        last_click = time.monotonic()
            await asyncio.sleep(_HC_POLL_S)
        return None

    # ─── Introspection ─────────────────────────────────────────────────────
    async def prewarm(self) -> None:
        if not self._started:
            await self.start()
        else:
            logger.info("engine_prewarmed browser_alive=%s", self.browser_alive)

    def clear_cache(self) -> None:
        self._cache.clear()

    @property
    def cache_stats(self) -> dict:
        return self._cache.stats()

    @property
    def browser_alive(self) -> bool:
        try:
            return self._browser is not None and self._browser.is_connected()
        except Exception:
            return False

    @property
    def pool_stats(self) -> dict:
        idle = self._free.qsize() if self._free is not None else 0
        return {
            "size": self.pool_size,
            "active": self._active,
            "idle": idle,
            "started": self._started,
            "inflight": len(self._inflight),
            "dedup_hits": self._dedup_hits,
            "cfsolve_enabled": self.cfsolve_enabled,
            "cfsolve_ok": self._cfsolve_ok,
            "cfsolve_fail": self._cfsolve_fail,
            "challenge_sessions": len(self._challenge_sessions),
            "challenge_cached": len(self._challenge_cache),
        }