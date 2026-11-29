"""Sync token polling — optimized for speed + human-like behavior.

Key improvements:
- Human warmup: random mouse movement + scroll before clicking (defeats
  Cloudflare behavioral analysis that detects instant clicks)
- Render delay: 0.3s (widget render time)
- Click cooldown: 1.5s (faster retries)
- Poll interval: 100ms (faster token detection)
"""
from __future__ import annotations
import logging, random, time
from typing import Optional
from patchright.sync_api import Page
from solver.constants import DEFAULT_UA
from solver.cursor import Cursor, Point

logger = logging.getLogger("solver.token")
_POLL_S = 0.10
_RENDER_DELAY = 0.5       # wait for widget to fully render
_CLICK_COOLDOWN = 2.0     # seconds between click retries
_MIN_TOK = 20


def wait_for_token(page: Page, timeout: int, widget_type: str) -> Optional[str]:
    deadline = time.monotonic() + timeout
    last_click = 0.0
    first_click = True

    # Phase 1: Render delay — let the widget iframe load.
    time.sleep(_RENDER_DELAY)

    while time.monotonic() < deadline:
        # Check for token (fast path).
        token = _eval_token(page)
        if token:
            return token
        token = _read_hidden(page)
        if token:
            return token
        _check_err(page)

        # Phase 2: Click the widget with human-like behavior.
        if widget_type != "invisible" and (time.monotonic() - last_click) > _CLICK_COOLDOWN:
            if first_click:
                # Human warmup: move mouse around before clicking.
                _human_warmup(page)
                first_click = False
            _click_widget(page)
            last_click = time.monotonic()

        time.sleep(_POLL_S)

    return None


def _human_warmup(page: Page):
    """Simulate human-like behavior before clicking the widget.

    Cloudflare's behavioral analysis detects bots that click instantly
    after page load. This function:
    1. Waits a random 0.5-1.5s (human reaction time)
    2. Moves the mouse to random positions (human browsing)
    3. Scrolls slightly (human reading)
    4. Then the actual click happens in _click_widget
    """
    try:
        # Human reaction delay.
        time.sleep(random.uniform(0.5, 1.5))

        # Random mouse movements (simulates reading the page).
        for _ in range(random.randint(2, 4)):
            x = random.uniform(100, 800)
            y = random.uniform(100, 400)
            page.mouse.move(x, y)
            time.sleep(random.uniform(0.1, 0.3))

        # Slight scroll (simulates browsing).
        page.mouse.wheel(0, random.randint(10, 50))
        time.sleep(random.uniform(0.2, 0.5))

        logger.debug("human_warmup done")
    except Exception:
        pass  # Don't let warmup errors block the solve.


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
    """Click the Turnstile checkbox with Bezier curve mouse movement.

    Uses our Cursor class (from solver/cursor.py) which generates
    human-like Bezier curve trajectories with overshoot, tremor, and
    micro-correction — same technique as Botright's HumanizeMouseTrajectory.
    """
    for sel in ('iframe[src*="challenges.cloudflare.com"]', '.cf-turnstile', '#cf-turnstile'):
        try:
            loc = page.locator(sel).first
            bd = loc.bounding_box(timeout=1500)
            if not bd or bd["width"] <= 0:
                continue
            # Click the checkbox (x≈30 from left, vertical center).
            x = bd["x"] + 30 + (random.random()-0.5)*4
            y = bd["y"] + bd["height"]/2 + (random.random()-0.5)*3
            # Use Cursor for human-like Bezier trajectory.
            try:
                cursor = Cursor(page)
                cursor.click(Point(x, y), speed=1.0, hesitate=round(random.uniform(20, 60)))
            except Exception:
                # Fallback to direct click if Cursor fails.
                page.mouse.click(x, y)
            return
        except:
            continue
