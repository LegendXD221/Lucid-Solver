"""Merged solver: subprocess Chrome + Chrome extension + patchright connect_over_cdp.

This combines ALL techniques into one unified approach:
1. Launch Chrome via subprocess (real browser, no Playwright launch artifacts)
2. Load Chrome extension that patches screenX/screenY in ALL frames (including
   cross-origin Turnstile iframes — the gap that add_init_script can't reach)
3. Connect patchright via connect_over_cdp (CDP stealth patches still apply)
4. Xvfb for true headful mode
5. Route interception for the Turnstile widget
6. OS-level click via page.mouse (extension ensures screenX/screenY are correct)
7. All stealth flags + proxy geo-location + human warmup

The key insight: Chrome extensions with "world": "MAIN" and "all_frames": true
inject into CROSS-ORIGIN IFRAMES. This is the one thing Playwright's
add_init_script CANNOT do reliably. The Turnstile widget runs inside a
cross-origin iframe from challenges.cloudflare.com, and Cloudflare reads
screenX/screenY from the click event INSIDE that iframe. Our extension
patches MouseEvent.prototype.screenX/screenY INSIDE the iframe.
"""
from __future__ import annotations

import json
import logging
import os
import random
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, unquote

from patchright.sync_api import Browser, Page, Playwright

from solver.constants import BROWSER_TYPES, DEFAULT_UA
from solver.stealth import get_launch_args, get_stealth_js

logger = logging.getLogger("solver.browser")

_EXTENSION_DIR = str(Path(__file__).parent / "stealth_ext")

_CHROME_VERSION = "158.0.8127.36"
_CHROME_MAJOR = "158"

_USER_AGENT_METADATA = {
    "brands": [
        {"brand": "Google Chrome", "version": _CHROME_MAJOR},
        {"brand": "Not.A/Brand", "version": "99"},
        {"brand": "Chromium", "version": _CHROME_MAJOR},
    ],
    "fullVersion": _CHROME_VERSION,
    "fullVersionList": [
        {"brand": "Google Chrome", "version": _CHROME_VERSION},
        {"brand": "Not.A/Brand", "version": "99.0.0.0"},
        {"brand": "Chromium", "version": _CHROME_VERSION},
    ],
    "platform": "Linux",
    "architecture": "x86",
    "bitness": "64",
    "platformVersion": "6.12.0",
    "model": "",
    "mobile": False,
}


def _lookup_proxy_geo(proxy_server: str) -> dict:
    try:
        ip = proxy_server.split("://")[-1].split(":")[0]
        url = f"http://ip-api.com/json/{ip}?fields=timezone,lat,lon,countryCode"
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            locale_map = {"US": "en-US", "GB": "en-GB", "DE": "de-DE", "FR": "fr-FR",
                         "NL": "nl-NL", "CA": "en-CA", "AU": "en-AU", "JP": "ja-JP"}
            locale = locale_map.get(data.get("countryCode", "US"), "en-US")
            return {
                "timezone": data.get("timezone", "America/New_York"),
                "latitude": data.get("lat", 40.7128),
                "longitude": data.get("lon", -74.0060),
                "locale": locale,
            }
    except Exception:
        return {"timezone": "America/New_York", "latitude": 40.7128,
                "longitude": -74.0060, "locale": "en-US"}


class BrowserLauncher:
    """Launches Chrome via subprocess + connects patchright via connect_over_cdp.

    This is the merged approach: real Chrome process with Chrome extension +
    patchright CDP stealth + Xvfb headful + all anti-detection flags.
    """

    def __init__(self, headless=True, useragent=None, browser_type="chrome", browser_path=None):
        self.headless = headless
        self.useragent = useragent or DEFAULT_UA
        self.browser_type = browser_type
        self.browser_path = browser_path or "/usr/bin/google-chrome-stable"
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._chrome_process: Optional[subprocess.Popen] = None
        self._debug_port = 9222
        self._user_data_dir = f"/tmp/chrome_profile_{os.getpid()}"

    def _ensure_browser(self) -> Browser:
        if self._browser is not None:
            try:
                if self._browser.is_connected():
                    return self._browser
            except Exception:
                pass
            logger.warning("browser disconnected, restarting")

        # Kill old Chrome process if any
        if self._chrome_process:
            try:
                self._chrome_process.kill()
                self._chrome_process.wait(timeout=3)
            except Exception:
                pass

        # Launch Chrome directly via subprocess (NOT via Playwright launch)
        args = [
            self.browser_path,
            f"--remote-debugging-port={self._debug_port}",
            f"--user-data-dir={self._user_data_dir}",
            f"--load-extension={_EXTENSION_DIR}",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            f"--user-agent={self.useragent}",
            "--window-position=100,100",
            "--window-size=1280,800",
            "--disable-blink-features=AutomationControlled",
            "--disable-features=IsolateOrigins,site-per-process",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-component-update",
            "--disable-domain-reliability",
            "--disable-extensions-except=" + _EXTENSION_DIR,  # allow only our extension
            "--disable-ipc-flooding-protection",
            "--password-store=basic",
            "--use-mock-keychain",
            "--disable-translate",
            "--disable-sync",
            "--disable-default-apps",
            "--mute-audio",
            "--hide-scrollbars",
            "--disable-infobars",
            "about:blank",
        ]

        # Set DISPLAY for Xvfb
        env = os.environ.copy()
        env["DISPLAY"] = os.environ.get("DISPLAY", ":99")

        logger.info("launching chrome via subprocess (port=%d, extension=%s)",
                     self._debug_port, _EXTENSION_DIR)
        self._chrome_process = subprocess.Popen(
            args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

        # Wait for Chrome to start and be ready
        time.sleep(3)

        # Connect patchright via connect_over_cdp
        from patchright.sync_api import sync_playwright
        self._playwright = sync_playwright().start()
        try:
            self._browser = self._playwright.chromium.connect_over_cdp(
                f"http://127.0.0.1:{self._debug_port}"
            )
            logger.info("connected to chrome via CDP (patchright stealth active)")
        except Exception as e:
            logger.error("failed to connect to chrome: %s", str(e)[:100])
            raise

        return self._browser

    def new_page(self, proxy: Optional[str] = None) -> Page:
        """Create a page with stealth JS + CDP UA override + geo-matching."""
        if proxy == "auto":
            proxy = "socks5://127.0.0.1:10800"

        sjs = get_stealth_js()
        browser = self._ensure_browser()

        # Get or create a context
        if proxy:
            proxy_dict = self.parse_proxy(proxy)
            geo = _lookup_proxy_geo(proxy_dict["server"])
            ctx = browser.new_context(
                user_agent=self.useragent,
                proxy=proxy_dict,
                timezone_id=geo["timezone"],
                geolocation={"latitude": geo["latitude"],
                             "longitude": geo["longitude"], "accuracy": 0.7},
                permissions=["geolocation", "notifications"],
                locale=geo["locale"],
                color_scheme="dark",
                ignore_https_errors=True,
                screen={"width": 1920, "height": 1080},
                viewport={"width": 1280, "height": 800},
            )
            logger.info("proxy_context timezone=%s locale=%s", geo["timezone"], geo["locale"])
        else:
            ctx = browser.new_context(
                user_agent=self.useragent,
                color_scheme="dark",
                ignore_https_errors=True,
                screen={"width": 1920, "height": 1080},
                viewport={"width": 1280, "height": 800},
                locale="en-US",
            )

        # Add stealth JS (belt and suspenders — extension already handles screenX/screenY)
        ctx.add_init_script(sjs)

        page = ctx.new_page()

        # CDP UA override with full metadata
        try:
            cdp = ctx.new_cdp_session(page)
            cdp.send("Emulation.setUserAgentOverride", {
                "userAgent": self.useragent,
                "acceptLanguage": "en-US",
                "platform": "Linux x86_64",
                "userAgentMetadata": _USER_AGENT_METADATA,
            })
            logger.info("cdp_ua_override set with full metadata")
        except Exception as e:
            logger.warning("cdp_ua_override failed: %s", str(e)[:80])

        page._stealth_context = ctx  # type: ignore[attr-defined]
        return page

    def stop(self):
        if self._browser:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
        if self._chrome_process:
            try:
                self._chrome_process.kill()
                self._chrome_process.wait(timeout=3)
            except Exception:
                pass
            self._chrome_process = None

    @staticmethod
    def parse_proxy(proxy_url: str) -> dict:
        if not any(proxy_url.startswith(s) for s in
                   ("http://", "https://", "socks5://", "socks5h://")):
            proxy_url = f"http://{proxy_url}"
        p = urlparse(proxy_url)
        if not p.hostname or not p.port:
            raise ValueError(f"invalid proxy: {proxy_url!r}")
        r: dict = {"server": f"{p.scheme}://{p.hostname}:{p.port}"}
        if p.username:
            r["username"] = unquote(p.username)
        if p.password:
            r["password"] = unquote(p.password)
        return r
