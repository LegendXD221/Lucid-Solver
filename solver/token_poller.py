"""Sync token polling — xdotool click for screenX/screenY bypass.

CRITICAL FIX: Cloudflare Turnstile detects CDP-dispatched mouse clicks
because MouseEvent.screenX/screenY are wrong when sent via CDP
Input.dispatchMouseEvent:
  - Real clicks: screenX/screenY in hundreds (relative to physical screen)
  - CDP clicks: screenX/screenY near 0 (relative to iframe)

This is a Chrome bug (since 2023, fix not merged yet). Cloudflare checks:
  if (screenY > 100) → human (pass)
  if (screenY < 100) → bot (fail)

SOLUTION: Use xdotool to perform REAL OS-level mouse clicks on the Xvfb
virtual display. xdotool generates real X11 mouse events that produce
correct screenX/screenY values, bypassing Cloudflare's CDP detection.

Requirements: Xvfb running on :99, xdotool installed, DISPLAY=:99 set.
"""
from __future__ import annotations
import logging, random, subprocess, time
from typing import Optional
from patchright.sync_api import Page
from solver.constants import DEFAULT_UA
from solver.cursor import Cursor, Point

logger = logging.getLogger("solver.token")
_POLL_S = 0.10
_RENDER_DELAY = 0.5
_CLICK_COOLDOWN = 2.0
_MIN_TOK = 20


def _xdotool_click(x: int, y: int):
    """Perform a REAL OS-level mouse click via xdotool.

    This bypasses Cloudflare's screenX/screenY detection because
    xdotool generates real X11 events with correct screen coordinates.
    """
    try:
        # Move to the position with human-like delay, then click
        subprocess.run(
            ["xdotool", "mousemove", str(int(x)), str(int(y)),
             "click", "--window", "$(xdotool getactivewindow)", "1"],
            timeout=5, capture_output=True, shell=False
        )
    except Exception:
        # Fallback: just click without window targeting
        try:
            subprocess.run(["xdotool", "mousemove", str(int(x)), str(int(y))],
                          timeout=3, capture_output=True)
            time.sleep(random.uniform(0.05, 0.15))
            subprocess.run(["xdotool", "click", "1"],
                          timeout=3, capture_output=True)
        except Exception as e:
            logger.warning("xdotool_failed: %s", str(e)[:60])


def wait_for_token(page: Page, timeout: int, widget_type: str) -> Optional[str]:
    deadline = time.monotonic() + timeout
    last_click = 0.0
    first_click = True

    time.sleep(_RENDER_DELAY)

    while time.monotonic() < deadline:
        token = _eval_token(page)
        if token:
            return token
        token = _read_hidden(page)
        if token:
            return token
        _check_err(page)

        if widget_type != "invisible" and (time.monotonic() - last_click) > _CLICK_COOLDOWN:
            if first_click:
                _human_warmup(page)
                first_click = False
            _click_widget_xdotool(page)
            last_click = time.monotonic()

        time.sleep(_POLL_S)

    return None


def _human_warmup(page: Page):
    """Simulate human-like behavior before clicking."""
    try:
        time.sleep(random.uniform(0.5, 1.5))
        for _ in range(random.randint(2, 4)):
            x = random.uniform(100, 800)
            y = random.uniform(100, 400)
            page.mouse.move(x, y)
            time.sleep(random.uniform(0.1, 0.3))
        page.mouse.wheel(0, random.randint(10, 50))
        time.sleep(random.uniform(0.2, 0.5))
    except Exception:
        pass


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


def _click_widget_xdotool(page: Page):
    """Find the Turnstile widget and click it with xdotool (real OS click).

    This bypasses Cloudflare's screenX/screenY detection by using
    xdotool to generate real X11 mouse events instead of CDP events.
    """
    for sel in ('iframe[src*="challenges.cloudflare.com"]', '.cf-turnstile', '#cf-turnstile'):
        try:
            loc = page.locator(sel).first
            bd = loc.bounding_box(timeout=1500)
            if not bd or bd["width"] <= 0:
                continue
            # Click the checkbox (x≈30 from left, vertical center)
            x = bd["x"] + 30 + (random.random()-0.5)*4
            y = bd["y"] + bd["height"]/2 + (random.random()-0.5)*3
            logger.info("xdotool_click x=%.0f y=%.0f", x, y)
            _xdotool_click(int(x), int(y))
            return
        except:
            continue
