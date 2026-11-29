"""Sync token polling — optimized for speed.

Improvements:
- Render delay reduced 1.0s → 0.3s (widget renders in ~300ms)
- Click cooldown reduced 3.0s → 1.5s (faster retries)
- Poll interval reduced 150ms → 100ms (faster token detection)
- Dual token check (callback var + hidden input) on every poll
"""
from __future__ import annotations
import logging, random, time
from typing import Optional
from patchright.sync_api import Page
from solver.constants import DEFAULT_UA

logger = logging.getLogger("solver.token")
_POLL_S = 0.10          # was 0.15 — faster polling
_RENDER_DELAY = 0.3     # was 1.0 — widget renders in ~300ms
_CLICK_COOLDOWN = 1.5   # was 3.0 — faster retry clicks
_MIN_TOK = 20


def wait_for_token(page: Page, timeout: int, widget_type: str) -> Optional[str]:
    deadline = time.monotonic() + timeout
    last_click = 0.0

    # Brief render delay — just enough for the iframe to appear.
    time.sleep(_RENDER_DELAY)

    while time.monotonic() < deadline:
        # Method 1: callback variable (fastest signal).
        token = _eval_token(page)
        if token:
            return token
        # Method 2: hidden input fallback.
        token = _read_hidden(page)
        if token:
            return token
        # Check for hard errors.
        _check_err(page)
        # Click the widget periodically.
        if widget_type != "invisible" and (time.monotonic() - last_click) > _CLICK_COOLDOWN:
            _click_widget(page)
            last_click = time.monotonic()
        time.sleep(_POLL_S)

    return None


def extract_useragent(page: Page) -> str:
    try:
        ua = page.evaluate("() => navigator.userAgent")
        if ua and isinstance(ua, str):
            return ua
    except:
        pass
    return DEFAULT_UA


def _eval_token(page: Page) -> Optional[str]:
    try:
        t = page.evaluate("() => window.__tsToken")
        if t and isinstance(t, str) and len(t) > _MIN_TOK:
            return t
    except:
        pass
    return None


def _read_hidden(page: Page) -> Optional[str]:
    try:
        v = page.input_value("[name=cf-turnstile-response]", timeout=150)
        if v and len(v) > _MIN_TOK:
            return v
    except:
        pass
    return None


def _check_err(page: Page):
    try:
        e = page.evaluate("() => window.__tsError")
        if e:
            raise RuntimeError(f"turnstile_error: {e}")
    except RuntimeError:
        raise
    except:
        pass


def _click_widget(page: Page):
    for sel in ('iframe[src*="challenges.cloudflare.com"]', '.cf-turnstile', '#cf-turnstile'):
        try:
            loc = page.locator(sel).first
            bd = loc.bounding_box(timeout=1500)
            if not bd or bd["width"] <= 0:
                continue
            x = bd["x"] + 30 + (random.random()-0.5)*6
            y = bd["y"] + bd["height"]/2 + (random.random()-0.5)*4
            page.mouse.click(x, y)
            return
        except:
            continue
