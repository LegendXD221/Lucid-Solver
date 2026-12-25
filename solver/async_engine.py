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
import traceback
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
from solver.utils import env_bool

logger = logging.getLogger("solver.engine")


class SolveError(RuntimeError):
    """Typed solver failure so API/logs expose a stable error_code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail or code
        super().__init__(f"{code}: {detail}" if detail and detail != code else code)


# ─── Timing constants ──────────────────────────────────────────────────────
# Polling at 10ms hammered the CDP pipe and starved page JS on 1.46 CPUs;
# 80ms cuts event-loop + browser overhead without adding perceptible latency.
_POLL_S = max(0.02, int(os.getenv("POLL_MS", "80")) / 1000.0)
_HC_POLL_S = max(0.01, int(os.getenv("HC_POLL_MS", "30")) / 1000.0)
_CLICK_RETRY_S = max(0.1, float(os.getenv("CLICK_RETRY_S", "0.4")))
_CLICK_ENABLED = os.getenv("CLICK_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
# Keep retrying until the token arrives or the solve budget expires; early
# clicks can land before the challenge iframe is interactive.
_MAX_CLICKS = max(1, int(os.getenv("MAX_CLICKS", "80"))) if _CLICK_ENABLED else 0
_MIN_TOKEN_LEN = 20
_CLICK_OFFSET_X = 30
_CLICK_OFFSET_Y = 34
_FIRST_CLICK_S = max(0.0, float(os.getenv("FIRST_CLICK_S", "0.1")))
_STATE_POLL_S = max(5.0, _POLL_S * 60.0)

# ─── Warm-up (load api.js once per context) ────────────────────────────────
_WARM_URL = "https://example.com/__warm__"
_WARM_HTML = (
    '<!DOCTYPE html><html><head><meta charset="utf-8"><title>warm</title>'
    '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js'
    '?onload=__tsLoad" async defer></script>'
    '<script>function __tsLoad(){document.title="ready";}</script>'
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
    return [tok, err, hid, box, Math.round(performance.now())];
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


def _sys_stats() -> Dict[str, Any]:
    """Cheap host/cgroup pressure snapshot for diagnosing slow solves."""
    out: Dict[str, Any] = {}
    try:
        out["load"] = [round(x, 1) for x in os.getloadavg()]
    except Exception:
        pass
    try:
        mi: Dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:") or line.startswith("MemAvailable:"):
                    k, v = line.split(":", 1)
                    mi[k] = int(v.split()[0]) // 1024
        out["mem_mb"] = mi
    except Exception:
        pass
    for key, path in (
        ("cg_mem_mb", "/sys/fs/cgroup/memory.current"),
        ("cg_peak_mb", "/sys/fs/cgroup/memory.peak"),
    ):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                out[key] = int(fh.read().strip()) // (1024 * 1024)
        except Exception:
            pass
    try:
        out["procs"] = sum(1 for n in os.listdir("/proc") if n.isdigit())
    except Exception:
        pass
    try:
        with open("/sys/fs/cgroup/cpu.max", "r", encoding="utf-8") as fh:
            out["cpu_max"] = fh.read().strip()
    except Exception:
        pass
    try:
        stat: Dict[str, int] = {}
        with open("/sys/fs/cgroup/cpu.stat", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) == 2 and parts[0] in (
                    "usage_usec", "nr_periods", "nr_throttled", "throttled_usec",
                ):
                    stat[parts[0]] = int(parts[1])
        out["cpu_stat"] = stat
    except Exception:
        pass
    try:
        chrome = 0
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/comm", "r", encoding="utf-8") as fh:
                    if fh.read().strip().lower().startswith("chrome"):
                        chrome += 1
            except OSError:
                pass
        out["chrome_procs"] = chrome
    except Exception:
        pass
    return out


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
        self.queue_timeout = float(os.getenv("QUEUE_TIMEOUT", "20"))
        self.timeout = float(os.getenv("SOLVE_TIMEOUT", "45"))
        self.max_retries = max(1, int(os.getenv("MAX_RETRIES", "1")))
        self.max_queue = max(0, int(os.getenv("MAX_QUEUE", "16")))
        self._waiting = 0
        self.recycle_every = max(0, int(os.getenv("RECYCLE_EVERY", "200")))
        self.cfsolve_bin = os.getenv("CFSOLVE_BIN", "").strip()
        self.cfsolve_profile = os.getenv("CFSOLVE_PROFILE", "").strip()
        paths_ok = bool(
            self.cfsolve_bin and self.cfsolve_profile
            and os.path.isfile(self.cfsolve_bin)
            and os.path.isfile(self.cfsolve_profile)
        )
        # Opt-in only: the request-based lane is broken against current
        # Cloudflare VM scripts and must not burn time on every solve.
        self.cfsolve_enabled = env_bool("CFSOLVE_ENABLED", False) and paths_ok
        self.cfsolve_fallback = env_bool("CFSOLVE_FALLBACK", True)
        self.cfsolve_timeout = float(os.getenv("CFSOLVE_TIMEOUT", str(self.timeout)))
        self.cfsolve_retry_s = float(os.getenv("CFSOLVE_RETRY_S", "60"))
        self.cfsolve_concurrency = max(1, int(os.getenv("CFSOLVE_CONCURRENCY", "4")))
        self._cfsolve_sem = asyncio.Semaphore(self.cfsolve_concurrency)
        self._cfsolve_ok = 0
        self._cfsolve_fail = 0
        self._cfsolve_down_until = 0.0
        self._cfsolve_disabled_reason = ""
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
        self._last_rebuild = 0.0
        max_conc = max(1, int(os.getenv("MAX_CONCURRENT_SOLVES", "2")))
        self.max_concurrent = max_conc
        self._solve_sem = asyncio.Semaphore(max_conc)
        self._started = False
        self._ua: str = DEFAULT_UA
        self._meta: Dict[str, Any] = {}
        self._cache = TokenCache()
        self._inflight: Dict[Tuple[Any, ...], asyncio.Future] = {}
        self._dedup_hits = 0
        self._active = 0
        self._reap_tasks: set[asyncio.Task] = set()
        self._token_states: Dict[int, Dict[str, Any]] = {}
        self._last_mem_check = 0.0
        # Cloudflare challenge / work.ink persistent contexts, pooled per proxy+UA.
        # A single shared context serialises every challenge request; a small
        # pool keeps cached hits parallel while staying inside the 4GB cgroup.
        self._challenge_sessions: Dict[str, Dict[str, Any]] = {}
        self._challenge_sessions_lock = asyncio.Lock()
        self._challenge_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._challenge_pool = max(1, int(os.getenv("CHALLENGE_POOL", "2")))
        self._challenge_max_sessions = max(
            self._challenge_pool, int(os.getenv("CHALLENGE_MAX_SESSIONS", "6"))
        )
        self._challenge_retry = env_bool("CHALLENGE_RETRY", True)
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
                "engine_started pool=%d conc=%d chrome=%s headless=%s display=%s sys=%s",
                self.pool_size, self.max_concurrent, version, self.headless,
                os.getenv("DISPLAY", ""), _sys_stats(),
            )

    async def stop(self) -> None:
        self._started = False
        for task in list(self._reap_tasks):
            task.cancel()
        self._reap_tasks.clear()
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
            # Xvfb has no GPU. Mesa's llvmpipe through ANGLE GL gives a
            # realistic OpenGL 4.6 WebGL2 context; SwiftShader reports a
            # software Vulkan adapter that Turnstile rejects with 600010.
            "--ignore-gpu-blocklist",
            "--use-gl=angle",
            "--use-angle=gl",
            # Compositing every frame through llvmpipe burns 1-3 CPU-seconds
            # per challenge on this 1.46-core cgroup.  Software compositing
            # keeps the ANGLE/llvmpipe WebGL2 context intact and cuts GPU
            # process cost to near zero without changing the WebGL renderer.
            "--disable-gpu-compositing",
        ]
        extra = os.getenv("EXTRA_ARGS", "").strip()
        if extra:
            args.extend(extra.split())
        ip = _cf_ipv4()
        if ip:
            args.append(f"--host-resolver-rules=MAP *.challenges.cloudflare.com {ip}")
        if self.headless:
            args.append("--headless=new")
        launch_proxy = os.getenv("LAUNCH_PROXY", "").strip()
        opts: Dict[str, Any] = {
            "headless": False,
            "args": args,
            "ignore_default_args": ["--enable-automation"],
            # No /dev/dri in the VM: force Mesa's software rasterizer so
            # ANGLE's GL backend can create the WebGL2 context.
            "env": {**os.environ, "LIBGL_ALWAYS_SOFTWARE": "1"},
        }
        if launch_proxy:
            opts["proxy"] = {"server": launch_proxy}
        if self.browser_path:
            opts["executable_path"] = self.browser_path
        elif self.browser_type == "chrome":
            opts["channel"] = "chrome"
        elif self.browser_type == "msedge":
            opts["channel"] = "msedge"
        return await self._pw.chromium.launch(**opts)

    async def _ctx_options(self, proxy: Optional[str]) -> Dict[str, Any]:
        # Keep the context native: context-level UA/locale emulation is a
        # detectable CDP signal on Cloudflare's managed challenge and causes
        # Turnstile error 600010.  The real Chrome build already has the UA
        # and client hints recorded in ``self._ua`` / ``self._meta``.
        opts: Dict[str, Any] = {
            "ignore_https_errors": True,
            "screen": {"width": 1920, "height": 1080},
            "viewport": {"width": 1280, "height": 800},
        }
        if proxy:
            p = BrowserLauncher.parse_proxy(proxy)
            geo = _lookup_proxy_geo(p["server"])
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
            geo = _lookup_proxy_geo(p["server"])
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
        # Do not inject the fingerprint-override script here: patchright already
        # masks CDP tells, and overriding navigator.plugins/WebGL in JS is
        # itself detectable (plugins becomes a plain Array, WebGL2 mismatches)
        # and caused Turnstile 600010 on real sitekeys.
        page = await ctx.new_page()
        await self._install_token_report(page)
        return ctx, page

    async def _install_token_report(self, page: Page) -> None:
        """Expose a binding the Turnstile callback fires on token issuance.

        Polling DOM state through evaluate can stall for seconds while the
        renderer main thread is busy; the binding wakes the solver directly.
        """
        loop = asyncio.get_running_loop()
        state: Dict[str, Any] = {"token": "", "error": "", "event": None}
        self._token_states[id(page)] = state

        def _on_report(source, value) -> None:
            if not isinstance(value, str) or not value:
                return
            if value.startswith("error:") or value in ("expired", "timeout", "unsupported"):
                state["error"] = value
            elif len(value) > _MIN_TOKEN_LEN:
                state["token"] = value
            else:
                return
            ev = state.get("event")
            if ev is not None:
                try:
                    loop.call_soon_threadsafe(ev.set)
                except Exception:
                    pass

        try:
            await page.expose_binding("__tsReport", _on_report)
        except Exception as exc:
            logger.warning(
                "expose_token_binding_failed: %s %s",
                type(exc).__name__, str(exc)[:120],
            )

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
                await slot.page.wait_for_function(
                    "() => document.title === 'ready'", timeout=5000,
                )
            finally:
                try:
                    await slot.page.unroute(_WARM_RE, _handle)
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("warm_slot_%d_failed: %s", slot.idx, str(exc)[:80])

    async def _reap_context(self, ctx: BrowserContext, delay: float = 0.0) -> None:
        try:
            if delay:
                await asyncio.sleep(delay)
            await asyncio.wait_for(ctx.close(), timeout=10.0)
        except Exception:
            pass

    async def _reset_slot(self, slot: _Slot, warm: bool = True) -> None:
        if self._browser is None or not self._browser.is_connected():
            await self._rebuild(force=True)
            if self._slot_healthy(slot):
                return
        # Serialize with _rebuild and other lifecycle mutations. A slot being
        # reset is never in the free queue, so this is the only writer.
        async with self._rebuild_lock:
            if self._browser is None or not self._browser.is_connected():
                raise RuntimeError("browser_disconnected")
            old_ctx = slot.ctx
            slot.ctx = None
            slot.page = None
            if old_ctx is not None:
                try:
                    await asyncio.wait_for(old_ctx.close(), timeout=1.5)
                except Exception:
                    task = asyncio.create_task(self._reap_context(old_ctx, delay=0.2))
                    self._reap_tasks.add(task)
                    task.add_done_callback(self._reap_tasks.discard)
            ctx, page = await asyncio.wait_for(self._open_context(None), timeout=8.0)
            slot.ctx, slot.page = ctx, page
            slot.solves = 0
            if warm:
                await self._warm_slot(slot)

    async def _rebuild(self, force: bool = False) -> None:
        """Relaunch Chrome after a crash or wedged renderer, reusing slot objects.

        Coalesces concurrent requests: if another task completed a rebuild
        after this caller decided it needed one, reuse that fresh browser.
        """
        requested_at = time.monotonic()
        async with self._rebuild_lock:
            if (
                self._browser is not None
                and self._browser.is_connected()
                and (not force or self._last_rebuild >= requested_at)
            ):
                return
            logger.warning("engine_rebuild browser relaunch force=%s", force)
            await self._drop_challenge_sessions()
            for slot in self._slots:
                slot.ctx = None
                slot.page = None
            if self._browser is not None:
                try:
                    await asyncio.wait_for(self._browser.close(), timeout=5.0)
                except Exception as exc:
                    logger.warning(
                        "engine_rebuild_close_browser_failed: %s %s",
                        type(exc).__name__, str(exc)[:80],
                    )
                self._browser = None
            if self._pw is not None:
                try:
                    await asyncio.wait_for(self._pw.stop(), timeout=5.0)
                except Exception as exc:
                    logger.warning(
                        "engine_rebuild_stop_pw_failed: %s %s",
                        type(exc).__name__, str(exc)[:80],
                    )
                self._pw = None
            try:
                self._pw = await asyncio.wait_for(
                    async_playwright().start(), timeout=15.0,
                )
                self._browser = await asyncio.wait_for(
                    self._launch(), timeout=25.0,
                )
                version = self._browser.version or "159.0.0.0"
                self._ua, self._meta = _ua_from_version(version)
                for slot in self._slots:
                    ctx, page = await asyncio.wait_for(
                        self._open_context(None), timeout=12.0,
                    )
                    slot.ctx, slot.page = ctx, page
                    slot.solves = 0
                await asyncio.gather(
                    *(self._warm_slot(slot) for slot in self._slots),
                    return_exceptions=True,
                )
                self._last_rebuild = time.monotonic()
                logger.info(
                    "engine_rebuilt slots=%d sys=%s", len(self._slots), _sys_stats(),
                )
            except Exception:
                for slot in self._slots:
                    slot.ctx = None
                    slot.page = None
                if self._browser is not None:
                    try:
                        await asyncio.wait_for(self._browser.close(), timeout=3.0)
                    except Exception:
                        pass
                    self._browser = None
                if self._pw is not None:
                    try:
                        await asyncio.wait_for(self._pw.stop(), timeout=3.0)
                    except Exception:
                        pass
                    self._pw = None
                raise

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
            raw_out = stdout.decode("utf-8", errors="replace").strip()
            raw_err = stderr.decode("utf-8", errors="replace").strip()
            if proxy:
                raw_out = raw_out.replace(proxy, "<proxy>")
                raw_err = raw_err.replace(proxy, "<proxy>")
            if proxy_arg:
                raw_out = raw_out.replace(proxy_arg, "<proxy>")
                raw_err = raw_err.replace(proxy_arg, "<proxy>")
            combined = f"{raw_out}\n{raw_err}"
            if "installs no program runner" in combined:
                raise SolveError(
                    "cfsolve_incompatible",
                    "the script installs no program runner",
                )
            if proc.returncode != 0:
                lines = [line for line in raw_err.splitlines() if line.strip()]
                detail = lines[-1] if lines else f"exit {proc.returncode}"
                raise SolveError("cfsolve_failed", detail[:160])
            token = raw_out
            if len(token) <= _MIN_TOKEN_LEN:
                raise SolveError("cfsolve_token_empty", "cfsolve returned no token")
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
                msg = str(exc)
                logger.warning("cfsolve_failed: %s", msg[:160])
                if "no program runner" in msg or isinstance(exc, SolveError) and exc.code == "cfsolve_incompatible":
                    # Script shape changed upstream; retrying this binary can
                    # never succeed, so disable the lane for this process.
                    self.cfsolve_enabled = False
                    self._cfsolve_disabled_reason = "incompatible_script_runner"
                    logger.warning(
                        "cfsolve_disabled: installed binary cannot parse the "
                        "current Cloudflare VM script",
                    )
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
                        error=f"cfsolve: {msg[:120]}",
                        extra={
                            "solver": "cfsolve",
                            "error_code": "cfsolve_failed",
                        },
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

        return await self._solve_browser(
            url, sitekey, proxy, widget_type, action, cdata,
            theme, size, language, appearance, execution, started,
        )

    async def _solve_browser(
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
        if not self._started:
            await self.start()
        assert self._free is not None
        if self._waiting >= self.max_queue:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return SolveResult(
                token=None,
                elapsed_ms=elapsed_ms,
                useragent=self._ua,
                status="failed",
                attempts=0,
                proxy_used=proxy,
                widget_type=widget_type,
                error=f"queue_full: {self._waiting} requests already waiting (max {self.max_queue})",
                extra={"solver": "browser", "error_code": "queue_full"},
            ).to_dict()
        self._waiting += 1
        slot_acquired = False
        sem_acquired = False
        try:
            try:
                await asyncio.wait_for(
                    self._solve_sem.acquire(), timeout=self.queue_timeout,
                )
                sem_acquired = True
            except asyncio.TimeoutError:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                return SolveResult(
                    token=None,
                    elapsed_ms=elapsed_ms,
                    useragent=self._ua,
                    status="failed",
                    attempts=0,
                    proxy_used=proxy,
                    widget_type=widget_type,
                    error=f"queue_timeout: no browser available within {self.queue_timeout:.0f}s",
                    extra={"solver": "browser", "error_code": "queue_timeout"},
                ).to_dict()
            try:
                slot = await asyncio.wait_for(self._free.get(), timeout=self.queue_timeout)
                slot_acquired = True
            except asyncio.TimeoutError:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                return SolveResult(
                    token=None,
                    elapsed_ms=elapsed_ms,
                    useragent=self._ua,
                    status="failed",
                    attempts=0,
                    proxy_used=proxy,
                    widget_type=widget_type,
                    error=f"queue_timeout: no browser available within {self.queue_timeout:.0f}s",
                    extra={"solver": "browser", "error_code": "queue_timeout"},
                ).to_dict()
        finally:
            self._waiting -= 1
            if sem_acquired and not slot_acquired:
                self._solve_sem.release()

        try:
            last_error: Optional[str] = None
            last_code: str = "unknown"
            last_stack: str = ""
            last_ua: Optional[str] = None
            deadline = started + max(1.0, self.timeout)
            self._active += 1
            slot_released = False
            solve_ok = False
            try:
                if proxy is None and not self._slot_healthy(slot):
                    try:
                        await asyncio.wait_for(
                            self._reset_slot(slot, warm=False),
                            timeout=min(10.0, max(0.5, deadline - time.monotonic())),
                        )
                    except Exception as prep_exc:
                        logger.warning(
                            "slot_prep_reset_failed slot=%d: %s %s",
                            slot.idx, type(prep_exc).__name__, str(prep_exc)[:100],
                        )
                for attempt in range(1, self.max_retries + 1):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.25:
                        last_code = "solve_timeout"
                        last_error = f"solve_timeout: exceeded {self.timeout:.1f}s budget"
                        break
                    try:
                        token, ua = await asyncio.wait_for(
                            self._solve_once(
                                slot, url, sitekey, proxy, widget_type, action, cdata,
                                theme, size, language, appearance, execution,
                                timeout=remaining,
                            ),
                            timeout=remaining + 0.2,
                        )
                        elapsed_ms = int((time.monotonic() - started) * 1000)
                        slot.solves += 1
                        logger.info(
                            "solve_success attempt=%d elapsed_ms=%d", attempt, elapsed_ms,
                        )
                        solve_ok = True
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
                        last_ua = self._ua
                        if isinstance(exc, SolveError):
                            last_code, last_error = exc.code, str(exc)
                        elif isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
                            last_code = "solve_timeout"
                            last_error = f"solve_timeout: exceeded {self.timeout:.1f}s budget"
                        else:
                            raw = str(exc)
                            if any(tok in raw for tok in (
                                "Target page, context or browser has been closed",
                                "Browser closed",
                                "browser has been closed",
                                "Target closed",
                            )):
                                last_code = "browser_crashed"
                            else:
                                last_code = type(exc).__name__
                            last_error = f"{type(exc).__name__}: {raw[:240]}"
                            last_stack = "".join(traceback.format_exception(
                                type(exc), exc, exc.__traceback__,
                            ))[-3000:]
                            logger.error(
                                "solve_exception code=%s error=%s stack=%s",
                                last_code, last_error[:200], last_stack[-1200:],
                            )
                        logger.warning(
                            "solve_attempt_failed %d code=%s error=%s",
                            attempt, last_code, last_error[:160],
                        )
                        # Never hold the HTTP response on browser recovery: recycle
                        # the slot in a detached task and release it when clean.
                        retry_ready = False
                        if attempt < self.max_retries and deadline - time.monotonic() > 1.0 and not proxy:
                            reset_budget = min(12.0, max(0.3, deadline - time.monotonic() - 0.3))
                            try:
                                await asyncio.wait_for(
                                    self._reset_slot(slot, warm=False), timeout=reset_budget,
                                )
                                retry_ready = True
                            except Exception as reset_exc:
                                logger.warning(
                                    "solve_retry_reset_failed: %s", type(reset_exc).__name__,
                                )
                        if retry_ready:
                            continue
                        break
            finally:
                if not slot_released:
                    slot_released = True
                    if not proxy and (not solve_ok or not self._slot_healthy(slot)):
                        # Failed solves leave stale routes/DOM/error state, and
                        # a timed-out reset can leave slot.page=None. Recycle in
                        # the background so a poisoned slot never hits the queue.
                        self._spawn_slot_recycle(slot)
                    elif proxy:
                        assert self._free is not None
                        if self._slot_healthy(slot):
                            self._free.put_nowait(slot)
                        else:
                            self._spawn_slot_recycle(slot)
                    else:
                        if self.recycle_every and slot.solves >= self.recycle_every:
                            try:
                                await asyncio.wait_for(
                                    self._reset_slot(slot, warm=False), timeout=2.0,
                                )
                            except Exception as recycle_exc:
                                logger.warning(
                                    "slot_recycle_failed: %s", str(recycle_exc)[:100],
                                )
                        assert self._free is not None
                        if self._slot_healthy(slot):
                            self._free.put_nowait(slot)
                        else:
                            self._spawn_slot_recycle(slot)
                self._active -= 1

            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.error(
                "solve_failed elapsed_ms=%d code=%s error=%s",
                elapsed_ms, last_code, last_error,
            )
            extra: Dict[str, Any] = {
                "solver": "browser",
                "error_code": last_code,
            }
            if last_stack:
                extra["stack"] = last_stack
            return SolveResult(
                token=None,
                elapsed_ms=elapsed_ms,
                useragent=last_ua or self._ua,
                status="failed",
                attempts=self.max_retries if last_code != "solve_timeout" else 1,
                error=last_error,
                proxy_used=proxy,
                widget_type=widget_type,
                extra=extra,
            ).to_dict()
        finally:
            self._solve_sem.release()

    def _spawn_slot_recycle(self, slot: _Slot) -> None:
        task = asyncio.create_task(self._recycle_slot(slot))
        self._reap_tasks.add(task)
        task.add_done_callback(self._reap_tasks.discard)

    def _slot_healthy(self, slot: _Slot) -> bool:
        try:
            return (
                slot.ctx is not None
                and slot.page is not None
                and not slot.page.is_closed()
                and self._browser is not None
                and self._browser.is_connected()
            )
        except Exception:
            return False

    async def _recycle_slot(self, slot: _Slot) -> None:
        healthy = False
        try:
            for attempt in (1, 2):
                try:
                    if self._browser is None or not self._browser.is_connected():
                        await self._rebuild(force=True)
                    else:
                        await asyncio.wait_for(
                            self._reset_slot(slot, warm=False), timeout=14.0,
                        )
                    if self._slot_healthy(slot):
                        healthy = True
                        break
                except Exception as attempt_exc:
                    logger.warning(
                        "slot_recycle_attempt_failed slot=%d attempt=%d: %s %s",
                        slot.idx, attempt, type(attempt_exc).__name__,
                        str(attempt_exc)[:100],
                    )
                    try:
                        await self._rebuild(force=True)
                    except Exception as rebuild_exc:
                        logger.error(
                            "slot_recycle_rebuild_failed slot=%d: %s %s",
                            slot.idx, type(rebuild_exc).__name__,
                            str(rebuild_exc)[:100],
                        )
                        await asyncio.sleep(0.5)
                        continue
                    if self._slot_healthy(slot):
                        healthy = True
                        break
        finally:
            if healthy and self._free is not None:
                self._free.put_nowait(slot)
            elif self._free is not None:
                retry = asyncio.create_task(self._recover_slot(slot))
                self._reap_tasks.add(retry)
                retry.add_done_callback(self._reap_tasks.discard)

    async def _recover_slot(self, slot: _Slot) -> None:
        while True:
            try:
                if self._browser is None or not self._browser.is_connected():
                    await self._rebuild(force=True)
                else:
                    await asyncio.wait_for(
                        self._reset_slot(slot, warm=False), timeout=14.0,
                    )
                if self._slot_healthy(slot):
                    logger.info("slot_recovered slot=%d", slot.idx)
                    if self._free is not None:
                        self._free.put_nowait(slot)
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "slot_recover_retry slot=%d: %s %s",
                    slot.idx, type(exc).__name__, str(exc)[:100],
                )
                try:
                    await self._rebuild(force=True)
                    if self._slot_healthy(slot):
                        logger.info("slot_recovered slot=%d", slot.idx)
                        if self._free is not None:
                            self._free.put_nowait(slot)
                        return
                except Exception as rebuild_exc:
                    logger.warning(
                        "slot_recover_rebuild_failed slot=%d: %s %s",
                        slot.idx, type(rebuild_exc).__name__,
                        str(rebuild_exc)[:100],
                    )
                await asyncio.sleep(1.0)

    async def _solve_once(
        self, slot: _Slot, url: str, sitekey: str, proxy: Optional[str],
        widget_type: str, action: Optional[str], cdata: Optional[str],
        theme: str, size: str, language: str, appearance: Optional[str],
        execution: Optional[str], timeout: Optional[float] = None,
    ) -> Tuple[str, str]:
        budget = max(0.5, float(timeout if timeout is not None else self.timeout))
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
            if slot.ctx is None or page is None:
                raise SolveError("slot_invalid", "slot has no live page")
            try:
                if page.is_closed():
                    raise SolveError("slot_invalid", "slot page is closed")
            except SolveError:
                raise
            except Exception as exc:
                raise SolveError(
                    "slot_invalid", f"slot page unavailable: {type(exc).__name__}"
                ) from exc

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

        net_on = env_bool("NET_LOG", False)
        net_hooks = []
        net_done = []
        net_seen = {}
        net_started = time.monotonic()
        console_msgs = []
        if net_on:
            def _net_req(req):
                net_seen[id(req)] = (time.monotonic(), req.url, req.resource_type, req.method, req)
            def _net_fin(req):
                st = net_seen.pop(id(req), None)
                if st:
                    net_done.append((st[0], time.monotonic(), st[1], st[2], st[3], req, None))
            def _net_fail(req):
                fail = ""
                try:
                    fail = str(req.failure or "")[:80]
                except Exception:
                    pass
                st = net_seen.pop(id(req), None)
                if st:
                    net_done.append((st[0], time.monotonic(), st[1], st[2], st[3], req, fail))
            def _console_ev(msg):
                try:
                    if msg.type in ("error", "warning") and len(console_msgs) < 20:
                        console_msgs.append(f"{msg.type}:{str(msg.text)[:140]}")
                except Exception:
                    pass
            net_hooks = [("request", _net_req), ("requestfinished", _net_fin), ("requestfailed", _net_fail), ("console", _console_ev)]
            for ev, cb in net_hooks:
                page.on(ev, cb)

        try:
            await page.route(pattern, _fulfill)
            try:
                await page.goto(
                    url, wait_until="commit",
                    timeout=max(1.0, budget) * 1000,
                )
            except Exception as exc:
                raw = str(exc)
                if "Timeout" in raw or "timeout" in raw:
                    raise SolveError("goto_timeout", f"page.goto exceeded {budget:.1f}s")
                raise
            t_goto = time.monotonic()
            remaining = max(0.3, (t0 + budget) - time.monotonic())
            try:
                token = await self._poll_token(page, widget_type, remaining)
            except Exception:
                if net_on:
                    await self._log_page_diag(
                        slot.idx, page, "poll_error", console_msgs,
                        time.monotonic() - t0,
                    )
                raise
            t_token = time.monotonic()
            if net_on:
                try:
                    items = []
                    for st, en, url, kind, method, req, fail in net_done:
                        status = None
                        if fail is None:
                            try:
                                resp = await asyncio.wait_for(req.response(), timeout=0.2)
                                status = resp.status if resp else None
                            except Exception:
                                status = None
                        items.append({
                            "u": url.replace("https://", "").replace("http://", "")[:110],
                            "k": kind, "s": round((st - net_started) * 1000),
                            "d": round((en - st) * 1000), "st": status, "f": fail,
                        })
                    items.sort(key=lambda x: x["d"], reverse=True)
                    logger.info("solve_net %s", json.dumps(items[:16])[:1600])
                except Exception:
                    pass
            logger.info(
                "solve_timing slot=%d goto=%dms token=%dms total=%dms budget=%dms",
                slot.idx,
                int((t_goto - t0) * 1000),
                int((t_token - t_goto) * 1000),
                int((t_token - t0) * 1000),
                int(budget * 1000),
            )
            if not token:
                if net_on:
                    await self._log_page_diag(
                        slot.idx, page, "token_empty", console_msgs,
                        time.monotonic() - t0,
                    )
                raise SolveError(
                    "token_empty_after_wait",
                    f"no token within {budget:.1f}s",
                )
            try:
                await asyncio.wait_for(page.unroute(pattern, _fulfill), timeout=0.5)
            except Exception:
                pass
            if ephemeral is None:
                # Unload the challenge page so its widget timers/rAF stop
                # burning the 1.46-CPU cgroup quota while the slot is idle.
                try:
                    await asyncio.wait_for(
                        page.goto("about:blank", wait_until="commit"), timeout=1.0,
                    )
                except Exception:
                    pass
            return token, self._ua
        finally:
            for ev, cb in net_hooks:
                try:
                    page.remove_listener(ev, cb)
                except Exception:
                    pass
            # On failure the slot is reset (fresh context) or the ephemeral
            # context closed, so unroute only needs to run on the success path.
            if ephemeral is not None:
                try:
                    await asyncio.wait_for(ephemeral.close(), timeout=1.0)
                except Exception:
                    pass

    async def _click_turnstile(
        self, page: Page, box: Optional[Any] = None,
    ) -> bool:
        """Click the Turnstile checkbox through the widget box coordinates.

        Cross-origin frame queries can block for seconds while the renderer
        main thread runs the challenge; real mouse events at the widget's
        checkbox offset are immediate and do not depend on frame access.
        """
        if box is None:
            try:
                box = await asyncio.wait_for(
                    page.evaluate(
                        """() => {
                            const el = document.querySelector('#cf-turnstile');
                            if (!el) return [0, 0, 0, 0];
                            const r = el.getBoundingClientRect();
                            return [r.x, r.y, r.width, r.height];
                        }"""
                    ),
                    timeout=0.5,
                )
            except Exception:
                return False
        if not (isinstance(box, (list, tuple)) and len(box) == 4):
            return False
        x, y, w, h = (float(v) for v in box)
        if w <= 15 or h <= 20:
            return False
        cx = x + min(_CLICK_OFFSET_X, w * 0.5)
        cy = y + min(_CLICK_OFFSET_Y, h * 0.5)
        try:
            await page.mouse.click(cx, cy)
            return True
        except Exception:
            return False

    async def _log_page_diag(
        self, slot_idx: int, page: Page, reason: str,
        console_msgs: List[str], elapsed: float,
    ) -> None:
        """Log browser/WebGL/widget state when a Turnstile attempt stalls."""
        try:
            info = await asyncio.wait_for(page.evaluate("""() => {
                let gl = null, vend = '', rend = '';
                try {
                    const c = document.createElement('canvas');
                    gl = c.getContext('webgl2') || c.getContext('webgl');
                    if (gl) {
                        const ex = gl.getExtension('WEBGL_debug_renderer_info');
                        if (ex) {
                            vend = gl.getParameter(ex.UNMASKED_VENDOR_WEBGL);
                            rend = gl.getParameter(ex.UNMASKED_RENDERER_WEBGL);
                        }
                    }
                } catch (e) {}
                const el = document.querySelector('#cf-turnstile');
                const r = el ? el.getBoundingClientRect() : null;
                const frames = Array.from(document.querySelectorAll('iframe')).map(f => ({
                    src: String(f.src || '').slice(0, 80),
                    w: f.offsetWidth, h: f.offsetHeight,
                }));
                return {
                    w: innerWidth, h: innerHeight, href: location.href.slice(0, 90),
                    ready: !!window.__tsReady,
                    err: document.documentElement.getAttribute('data-ts-err'),
                    box: r ? [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)] : null,
                    frames: frames, gl: (vend + '|' + rend).slice(0, 120),
                };
            }"""), timeout=0.7)
            fr_info = []
            for fr in list(page.frames)[:4]:
                if "challenges.cloudflare.com" in (fr.url or ""):
                    entry = {"u": (fr.url or "")[:80]}
                    try:
                        txt = await asyncio.wait_for(
                            fr.evaluate(
                                "() => String(document.body ? document.body.innerText : '')"
                                ".trim().slice(0, 180)"
                            ),
                            timeout=0.5,
                        )
                        if txt:
                            entry["t"] = txt
                    except Exception:
                        pass
                    fr_info.append(entry)
            logger.info(
                "solve_diag slot=%d reason=%s elapsed_ms=%d sys=%s info=%s frames=%s console=%s",
                slot_idx, reason, int(elapsed * 1000),
                json.dumps(_sys_stats(), ensure_ascii=False),
                json.dumps(info, ensure_ascii=False)[:700],
                json.dumps(fr_info, ensure_ascii=False)[:500],
                json.dumps(console_msgs[-6:], ensure_ascii=False)[:500],
            )
        except Exception as exc:
            logger.info(
                "solve_diag slot=%d reason=%s failed=%s",
                slot_idx, reason, type(exc).__name__,
            )

    async def _poll_token(self, page: Page, widget_type: str,
                          timeout: float) -> Optional[str]:
        _poll_started = time.monotonic()
        deadline = _poll_started + max(0.2, timeout)
        token_state = self._token_states.get(id(page))
        ev: Optional[asyncio.Event] = None
        if token_state is not None:
            token_state["token"] = ""
            token_state["error"] = ""
            ev = asyncio.Event()
            token_state["event"] = ev
        # Our own rendered template lays the widget out at the body margin;
        # this fallback box keeps clicks flowing until the live box lands.
        box_holder: Dict[str, Any] = {"box": [8.0, 8.0, 300.0, 69.0]}
        clicks = 0
        stop = asyncio.Event()
        can_click = widget_type != "invisible" and _MAX_CLICKS > 0

        async def _click_loop() -> None:
            nonlocal clicks
            try:
                if _FIRST_CLICK_S > 0:
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=_FIRST_CLICK_S)
                        return
                    except asyncio.TimeoutError:
                        pass
                while (
                    can_click
                    and not stop.is_set()
                    and clicks < _MAX_CLICKS
                    and time.monotonic() < deadline - 0.5
                ):
                    x, y, w, h = box_holder["box"]
                    if w > 15 and h > 20:
                        cx = x + min(_CLICK_OFFSET_X, w * 0.5)
                        cy = y + min(_CLICK_OFFSET_Y, h * 0.5)
                        try:
                            await asyncio.wait_for(page.mouse.click(cx, cy), timeout=5.0)
                            clicks += 1
                            if clicks <= 3 or clicks % 5 == 0:
                                logger.info(
                                    "solve_click n=%d at_ms=%d box=%.0fx%.0f",
                                    clicks,
                                    int((time.monotonic() - _poll_started) * 1000),
                                    w, h,
                                )
                        except Exception:
                            pass
                    wait_s = min(
                        _CLICK_RETRY_S,
                        max(0.01, deadline - time.monotonic() - 0.5),
                    )
                    if wait_s <= 0.011:
                        return
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=wait_s)
                        return
                    except asyncio.TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception:
                return

        clicker = asyncio.create_task(_click_loop()) if can_click else None
        eval_errors = 0
        last_poll = 0.0
        try:
            while time.monotonic() < deadline:
                if token_state is not None:
                    tok = str(token_state.get("token") or "")
                    if len(tok) > _MIN_TOKEN_LEN:
                        return tok
                    err = str(token_state.get("error") or "")
                    if err:
                        raise SolveError("turnstile_error", err)
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    break
                # State polling is a slow fallback; the binding wakes us first.
                if now - last_poll < _STATE_POLL_S:
                    wait_s = min(
                        _STATE_POLL_S - (now - last_poll), max(0.01, remaining),
                    )
                    if ev is not None:
                        ev.clear()
                        try:
                            await asyncio.wait_for(ev.wait(), timeout=wait_s)
                        except asyncio.TimeoutError:
                            pass
                    else:
                        await asyncio.sleep(wait_s)
                    continue
                last_poll = time.monotonic()
                try:
                    state = await asyncio.wait_for(
                        page.evaluate(_POLL_JS),
                        timeout=min(1.0, max(0.15, deadline - time.monotonic())),
                    )
                    eval_errors = 0
                except asyncio.TimeoutError:
                    eval_errors += 1
                    state = None
                except Exception:
                    eval_errors += 1
                    state = None
                if eval_errors >= 30:
                    raise SolveError(
                        "page_unresponsive",
                        f"poll evaluate failed {eval_errors} times consecutively",
                    )
                if state:
                    tok, err, hidden, box = state[0], state[1], state[2], state[3]
                    if isinstance(box, (list, tuple)) and len(box) == 4:
                        bx = [float(v) for v in box]
                        if bx[2] > 15 and bx[3] > 20:
                            box_holder["box"] = bx
                    token = tok if (tok and len(tok) > _MIN_TOKEN_LEN) else ""
                    if not token and hidden and len(hidden) > _MIN_TOKEN_LEN:
                        token = hidden
                    if token:
                        return token
                    if err:
                        raise SolveError("turnstile_error", str(err))
            return None
        finally:
            stop.set()
            if clicker is not None:
                clicker.cancel()
                await asyncio.gather(clicker, return_exceptions=True)
            if token_state is not None and token_state.get("event") is ev:
                token_state["event"] = None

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
                await asyncio.wait_for(sess["ctx"].close(), timeout=1.5)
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
        base = f"{proxy or 'direct'}|{self._ua}"
        if self._browser is None or not self._browser.is_connected():
            await self._rebuild()
        async with self._challenge_sessions_lock:
            alive: list[Dict[str, Any]] = []
            for sess in list(self._challenge_sessions.values()):
                if sess.get("base") != base:
                    continue
                try:
                    _ = sess["ctx"].pages
                except Exception:
                    self._challenge_sessions.pop(sess["key"], None)
                    continue
                alive.append(sess)
            if alive:
                idle = [s for s in alive if not s["lock"].locked()]
                if idle:
                    sess = min(idle, key=lambda s: s["last_used"])
                    sess["last_used"] = time.monotonic()
                    return sess
                if len(alive) < self._challenge_pool:
                    return await self._new_challenge_session_locked(base, proxy)
                # Pool saturated: hand back the least recently used slot; the
                # caller waits on its lock under the request's own timeout.
                sess = min(alive, key=lambda s: s["last_used"])
                sess["last_used"] = time.monotonic()
                return sess
            return await self._new_challenge_session_locked(base, proxy)

    async def _new_challenge_session_locked(
        self, base: str, proxy: Optional[str],
    ) -> Dict[str, Any]:
        await self._evict_challenge_session_locked()
        if self._browser is None or not self._browser.is_connected():
            raise RuntimeError("browser_disconnected")
        # Native headless Chrome UA/client hints stay perfectly consistent;
        # challenge contexts must not emulate locale or UA.
        opts = await self._challenge_ctx_options(proxy)
        digest = hashlib.sha256(base.encode("utf-8")).hexdigest()[:20]
        state_path = os.path.join(self._challenge_state_dir, f"{digest}.json")
        if os.path.isfile(state_path):
            opts["storage_state"] = state_path
        try:
            ctx = await self._browser.new_context(**opts)
        except Exception:
            opts.pop("storage_state", None)
            ctx = await self._browser.new_context(**opts)
        slot = sum(1 for s in self._challenge_sessions.values() if s.get("base") == base)
        key = f"{base}#{slot}"
        sess = {
            "key": key,
            "base": base,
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
        key = (sess.get("base") or sess["key"], (host or "").lower())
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
        self._challenge_cache[((sess.get("base") or sess["key"]), host)] = {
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

    async def _fast_cached_challenge(
        self, ctx: BrowserContext, url: str, proxy: Optional[str], host: str,
        cached_cookies: Optional[list], started: float,
    ) -> Optional[Dict[str, Any]]:
        """Validate a cached cf_clearance with one HTTP request, no page spin-up."""
        if not cached_cookies or proxy:
            # A context-bound API request cannot be routed through the
            # per-context proxy, so proxied hosts always use the page path.
            return None
        headers = client_hints(self._meta)
        try:
            resp = await asyncio.wait_for(
                ctx.request.get(
                    url, headers=headers, max_redirects=10, timeout=6000,
                ),
                timeout=7.0,
            )
        except Exception:
            return None
        try:
            status = int(resp.status)
            hdrs = {str(k).lower(): v for k, v in resp.headers.items()}
            mitigated = str(hdrs.get("cf-mitigated") or "")
            body = await resp.text()
            final_url = resp.url
        except Exception:
            return None
        if status != 200 or mitigated.lower() == "challenge" or len(body) < 200:
            return None
        try:
            cookies = await ctx.cookies()
        except Exception:
            return None
        clearance = cf_clearance_value(cookies, host)
        if not clearance:
            return None
        elapsed_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "challenge_success host=%s elapsed_ms=%d cached=True clicks=0 fast=1",
            host, elapsed_ms,
        )
        payload: Dict[str, Any] = {
            "ok": True, "status": "success", "error": None, "detail": "",
            "url": final_url, "finalUrl": final_url, "title": "",
            "html": body[:500_000], "httpStatus": status,
            "cfMitigated": mitigated, "clicks": 0, "loops": 0,
            "netErrors": [], "widget_type": "cloudflare",
            "cookies": cookie_strings(cookies, host),
            "cookieObjects": cookie_objects(cookies),
            "cf_clearance": clearance,
            "userAgent": self._ua,
            "clientHints": headers,
            "proxy": proxy,
            "cached": True,
            "elapsedMs": elapsed_ms,
            "elapsed_ms": elapsed_ms,
        }
        return payload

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
                    fast = await self._fast_cached_challenge(
                        ctx, url, proxy, host, cached_cookies, started,
                    )
                    if fast is not None:
                        return fast
                try:
                    pre_cookies = await ctx.cookies()
                    pre_clear = bool(cf_clearance_value(pre_cookies, host))
                except Exception:
                    pre_clear = False
                cached_hit = bool(cached_cookies) or pre_clear
                attempts = (
                    2 if self._challenge_retry and float(timeout) >= 25.0 else 1
                )
                last_payload: Optional[Dict[str, Any]] = None
                for attempt in range(attempts):
                    remaining = float(timeout) - (time.monotonic() - started)
                    if remaining < 4.0:
                        break
                    page = None
                    tracker = PageTracker(url)
                    try:
                        try:
                            page = await ctx.new_page()
                        except Exception:
                            await self._rebuild()
                            sess = await self._get_challenge_session(proxy)
                            ctx = sess["ctx"]
                            page = await ctx.new_page()
                        tracker.attach(page)
                        ch = await clear_cloudflare_challenge(
                            page, url, remaining, tracker,
                            cached_cookies=cached_cookies if attempt == 0 else None,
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
                        material = await self._session_material(
                            page, ctx, ch.get("final_url") or url, proxy,
                            elapsed_ms, cached_hit,
                        )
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
                                "challenge_success host=%s elapsed_ms=%d cached=%s clicks=%d attempt=%d",
                                host, elapsed_ms, cached_hit,
                                ch.get("clicks", 0), attempt + 1,
                            )
                            return payload
                        logger.warning(
                            "challenge_failed host=%s error=%s detail=%s attempt=%d",
                            host, error, redact_proxy(detail, proxy)[:240],
                            attempt + 1,
                        )
                        last_payload = payload
                        if error not in (
                            "challenge_timeout", "missing_clearance",
                            "challenge_clearance_loop", "challenge_failed",
                            "cf_block_page",
                        ):
                            break
                    finally:
                        if page is not None:
                            tracker.detach(page)
                            try:
                                await page.close()
                            except Exception:
                                pass
                if last_payload is not None:
                    return last_payload
                elapsed = int((time.monotonic() - started) * 1000)
                return {
                    "ok": False, "status": "failed", "error": "challenge_timeout",
                    "detail": f"timeout_s={timeout:.0f} elapsed_ms={elapsed}",
                    "url": url, "finalUrl": url, "title": "", "html": "",
                    "httpStatus": 0, "cfMitigated": "", "clicks": 0, "loops": 0,
                    "netErrors": [], "widget_type": "cloudflare",
                    "cookies": [], "cookieObjects": [], "cf_clearance": "",
                    "userAgent": self._ua, "clientHints": client_hints(self._meta),
                    "proxy": proxy, "cached": cached_hit,
                    "elapsedMs": elapsed, "elapsed_ms": elapsed,
                }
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
            if self._slot_healthy(slot):
                self._free.put_nowait(slot)
            else:
                self._spawn_slot_recycle(slot)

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
            "waiting": self._waiting,
            "max_queue": self.max_queue,
            "queue_timeout_s": self.queue_timeout,
            "solve_timeout_s": self.timeout,
            "cfsolve_enabled": self.cfsolve_enabled,
            "cfsolve_ok": self._cfsolve_ok,
            "cfsolve_fail": self._cfsolve_fail,
            "cfsolve_disabled_reason": self._cfsolve_disabled_reason,
            "challenge_sessions": len(self._challenge_sessions),
            "challenge_pool": self._challenge_pool,
            "challenge_cached": len(self._challenge_cache),
        }