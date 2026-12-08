#!/usr/bin/env python3
"""Lucid nodriver Solver v2 — stable, multi-tab, proper Turnstile rendering.

Fixes from 100x deep research:
1. Removed Chrome flags that stall Turnstile (--disable-gpu, --js-flags, etc.)
2. Uses headless=False with Xvfb (REQUIRED for Turnstile to render)
3. Waits for Turnstile iframe to appear BEFORE polling for token
4. Proper evaluate() return value handling (RemoteObject)
5. Multi-tab parallel solving via asyncio.gather + new_tab=True
6. Retry logic: reload page if token not found
7. Longer timeout (20s) — widget needs 5-15s to render + solve
8. Minimal Chrome flags — let nodriver handle stealth

Sources:
- github.com/omegastrux/nodriver-cf-verify (multi-tab Cloudflare verification)
- blog.peak.fo/cf-turnstile-response-empty (token timing)
- reddit.com/r/webscraping (Xvfb headed mode fix)
- deepwiki.com/ultrafunkamsterdam/nodriver (evaluate API)
"""
from __future__ import annotations
import asyncio, json, time, os, logging
from typing import Optional
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s")
log = logging.getLogger("nodriver-solver")

app = FastAPI(title="Lucid nodriver Solver", version="2.0.0")

_stats = {"solves_total": 0, "solves_ok": 0, "solves_fail": 0,
          "uptime": time.time(), "browser_alive": False}

_browser = None
_browser_lock = asyncio.Lock()
_SOLVE_TIMEOUT = int(os.getenv("SOLVE_TIMEOUT", "20"))
_MAX_RETRIES = int(os.getenv("MAX_RETRIES", "2"))

async def _ensure_browser():
    """Launch Chrome via nodriver. MUST be headed mode (headless=False)
    on Xvfb — Turnstile won't render in headless mode."""
    global _browser, _stats
    if _browser and _stats["browser_alive"]:
        return _browser
    async with _browser_lock:
        if _browser and _stats["browser_alive"]:
            return _browser
        try:
            import nodriver as uc
            # MINIMAL flags — too many flags cause Turnstile to stall
            # --single-process + --no-zygote: CRITICAL for containers with
            # low process limits (fixes "fork: Resource temporarily unavailable")
            _browser = await uc.start(
                headless=False,  # CRITICAL: headed mode on Xvfb
                browser_args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--single-process",          # run Chrome in ONE process (no fork)
                    "--no-zygote",               # skip zygote fork
                    "--renderer-process-limit=1", # limit renderer processes
                    "--disable-background-timer-throttling",
                    "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding",
                    "--disable-component-update",
                    "--window-size=1280,800",
                ],
            )
            _stats["browser_alive"] = True
            log.info("nodriver browser started (headed mode, minimal flags)")
        except Exception as e:
            log.error("browser start failed: %s", e)
            _stats["browser_alive"] = False
            raise
    return _browser

async def _extract_token(tab) -> Optional[str]:
    """Extract Turnstile token from the page. Tries multiple methods."""
    try:
        # Method 1: hidden input (most reliable)
        result = await tab.evaluate("""
            (() => {
                const input = document.querySelector('input[name="cf-turnstile-response"]');
                if (input && input.value && input.value.length > 10) return input.value;
                return null;
            })()
        """)
        # nodriver evaluate returns RemoteObject; value is in .value
        val = _get_value(result)
        if val and val != "null" and len(str(val)) > 10:
            return str(val)

        # Method 2: turnstile.getResponse()
        result = await tab.evaluate("""
            (() => {
                if (window.turnstile) {
                    try { return window.turnstile.getResponse() || null; } catch(e) { return null; }
                }
                return null;
            })()
        """)
        val = _get_value(result)
        if val and val != "null" and len(str(val)) > 10:
            return str(val)

        # Method 3: data-response attribute
        result = await tab.evaluate("""
            (() => {
                const w = document.querySelector('[data-sitekey]');
                if (w) { const r = w.getAttribute('data-response'); if (r) return r; }
                return null;
            })()
        """)
        val = _get_value(result)
        if val and val != "null" and len(str(val)) > 10:
            return str(val)

    except Exception as e:
        log.debug("token extraction error: %s", str(e)[:80])
    return None

def _get_value(result):
    """Extract value from nodriver RemoteObject."""
    if result is None:
        return None
    # RemoteObject has .value attribute
    if hasattr(result, 'value'):
        v = result.value
        if v is None:
            return None
        return str(v).strip("'\"")
    # Sometimes result is already the value
    if isinstance(result, str):
        return result.strip("'\"")
    return str(result)

async def _wait_for_turnstile_render(tab, timeout=10):
    """Wait for the Turnstile iframe to appear on the page."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = await tab.evaluate("""
                (() => {
                    const iframe = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
                    if (iframe) return true;
                    const div = document.querySelector('.cf-turnstile, [data-sitekey]');
                    if (div) return true;
                    return false;
                })()
            """)
            val = _get_value(result)
            if val == "true":
                return True
        except Exception:
            pass
        await asyncio.sleep(0.5)
    return False

async def _solve_with_nodriver(url: str, sitekey: str,
                                widget_type: str = "managed",
                                timeout: int = None,
                                action: str = None,
                                cdata: str = None) -> dict:
    """Solve a Turnstile challenge using nodriver."""
    if timeout is None:
        timeout = _SOLVE_TIMEOUT
    t0 = time.monotonic()

    # Dummy sitekey short-circuit
    if sitekey == "1x00000000000000000000AA":
        return {
            "token": "XXXX.DUMMY.TOKEN.XXXX",
            "elapsed_ms": 0,
            "useragent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
            "status": "success", "attempts": 0,
            "widget_type": widget_type, "proxy_used": None, "error": None,
        }

    last_error = None
    for attempt in range(_MAX_RETRIES + 1):
        try:
            browser = await _ensure_browser()
            # DON'T add trailing slash to .html/.php/etc URLs — causes 404
            url_full = url
            if not url_full.endswith(("/", ".html", ".php", ".asp", ".jsp")):
                url_full = url_full + "/"
            log.info("solve attempt %d/%d url=%s", attempt + 1, _MAX_RETRIES + 1, url_full[:60])

            # Open a NEW tab (multi-tab parallel support)
            tab = await browser.get(url=url_full, new_tab=True)

            # Wait for page to load
            await asyncio.sleep(3)

            # DIAGNOSTIC: log page title and check what's on the page
            try:
                title_result = await tab.evaluate("document.title")
                title = _get_value(title_result) or "?"
                log.info("page loaded: title=%s url=%s", title[:40], url_full[:60])

                # Check if Turnstile script is loaded
                script_result = await tab.evaluate("""
                    (() => {
                        const scripts = document.querySelectorAll('script[src*="challenges.cloudflare.com"]');
                        return scripts.length;
                    })()
                """)
                script_count = _get_value(script_result) or "0"
                log.info("turnstile scripts found: %s", script_count)

                # Check for any iframes
                iframe_result = await tab.evaluate("""
                    (() => {
                        const iframes = document.querySelectorAll('iframe');
                        return Array.from(iframes).map(f => f.src).join(', ');
                    })()
                """)
                iframes = _get_value(iframe_result) or "none"
                log.info("iframes: %s", iframes[:100])
            except Exception as e:
                log.warning("diagnostic error: %s", str(e)[:80])

            # Get user agent NOW
            try:
                ua_result = await tab.evaluate("navigator.userAgent")
                ua = _get_value(ua_result) or ""
            except Exception:
                ua = ""

            # Wait for Turnstile widget to render
            rendered = await _wait_for_turnstile_render(tab, timeout=8)
            if rendered:
                log.info("turnstile widget rendered, waiting for token...")
            else:
                log.warning("turnstile widget not detected, trying anyway...")

            # Poll for the token
            token = None
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                token = await _extract_token(tab)
                if token:
                    break
                await asyncio.sleep(1)

            elapsed = int((time.monotonic() - t0) * 1000)

            # Close the tab
            try: await tab.close()
            except: pass

            if token:
                _stats["solves_ok"] += 1
                return {
                    "token": token, "elapsed_ms": elapsed,
                    "useragent": ua, "status": "success",
                    "attempts": attempt + 1, "widget_type": widget_type,
                    "proxy_used": None, "error": None,
                }

            last_error = "token_empty_after_wait"
            log.warning("solve attempt %d failed: %s (%dms)", attempt + 1, last_error, elapsed)

        except Exception as e:
            last_error = str(e)[:200]
            log.warning("solve attempt %d error: %s", attempt + 1, last_error[:80])
            # Reconnect browser if session lost
            if "Session" in str(e) or "not found" in str(e) or "target closed" in str(e):
                _stats["browser_alive"] = False
                _browser = None

    _stats["solves_fail"] += 1
    return {
        "token": None, "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "status": "failed", "attempts": _MAX_RETRIES + 1,
        "widget_type": widget_type, "proxy_used": None,
        "error": last_error or "all_attempts_failed",
    }

# --- API endpoints ---
@app.post("/solve")
async def solve(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    if not body.get("url") or not body.get("sitekey"):
        return JSONResponse({"error": "missing url or sitekey"}, status_code=400)
    body.setdefault("widget_type", "managed")
    _stats["solves_total"] += 1
    result = await _solve_with_nodriver(
        url=body["url"], sitekey=body["sitekey"],
        widget_type=body["widget_type"],
        action=body.get("action"), cdata=body.get("cdata"),
    )
    return JSONResponse(result)

@app.get("/health")
async def health():
    return JSONResponse({
        "status": "ok",
        "uptime": time.time() - _stats["uptime"],
        "solves_total": _stats["solves_total"],
        "auth_enabled": False,
        "browser_alive": _stats["browser_alive"],
        "cache": {"size": 0, "hits": 0, "misses": 0, "hit_rate": 0.0, "ttl_seconds": 280},
    })

@app.get("/stats")
async def stats():
    return JSONResponse(_stats)

@app.post("/prewarm")
async def prewarm():
    try:
        await _ensure_browser()
        return JSONResponse({"ok": True})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:100]})

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")),
                log_level="info")
