"""Sync browser lifecycle with Botright-level anti-detection.

Key improvements from deep Botright + QIN2DIM analysis:
1. CDP Emulation.setUserAgentOverride with FULL userAgentMetadata
   (brands, platform, architecture, bitness, fullVersionList)
   Cloudflare checks Sec-CH-UA Client Hints — without this metadata,
   there's a mismatch between UA string and Client Hints → instant detection.

2. 69 Chrome launch flags (WebRTC leak prevention, canvas noise, etc.)

3. Proxy geo-location matching (timezone, geolocation, locale match proxy IP)

4. Chrome's new headless mode (--headless=new) instead of old headless

5. ignore_default_args=["--enable-automation"]
"""
from __future__ import annotations
import json
import logging
import random
import urllib.request
from typing import Any, Dict, Optional
from urllib.parse import unquote, urlparse

from patchright.sync_api import Browser, Page, Playwright

from solver.constants import BROWSER_TYPES, DEFAULT_UA
from solver.stealth import get_launch_args, get_stealth_js

logger = logging.getLogger("solver.browser")

# Chrome version extracted from DEFAULT_UA
_CHROME_VERSION = "158.0.8127.36"
_CHROME_MAJOR = "158"

# Full userAgentMetadata for CDP Emulation.setUserAgentOverride.
# This is what Cloudflare checks via Sec-CH-UA Client Hints headers.
# Without it, the browser sends inconsistent headers → instant detection.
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
    """Look up geographic info for a proxy IP."""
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
    def __init__(self, headless=True, useragent=None, browser_type="chrome", browser_path=None):
        self.headless = headless
        self.useragent = useragent or DEFAULT_UA
        self.browser_type = browser_type
        self.browser_path = browser_path
        if self.browser_type not in BROWSER_TYPES:
            self.browser_type = "chromium"
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None

    def _ensure_browser(self) -> Browser:
        if self._browser is not None:
            try:
                if not self._browser.is_connected():
                    raise RuntimeError("disconnected")
                return self._browser
            except Exception:
                logger.warning("browser_crashed, restarting")
                self._browser = None
                if self._playwright:
                    try: self._playwright.stop()
                    except: pass
                    self._playwright = None
        from patchright.sync_api import sync_playwright
        self._playwright = sync_playwright().start()
        self._browser = self._do_launch(self._playwright)
        logger.info("browser_started type=%s", self.browser_type)
        return self._browser

    def _do_launch(self, pw: Playwright, proxy: Optional[str] = None) -> Browser:
        args = get_launch_args()
        if self.useragent:
            args.append(f"--user-agent={self.useragent}")
        opts: Dict[str, Any] = {
            "headless": False,  # Don't let Playwright add old --headless flag
            "args": args + ["--headless=new"],  # Chrome's new headless mode
            "ignore_default_args": ["--enable-automation"],
        }
        if self.browser_path:
            opts["executable_path"] = self.browser_path
        elif self.browser_type == "chrome":
            opts["channel"] = "chrome"
        elif self.browser_type == "msedge":
            opts["channel"] = "msedge"
        if proxy:
            opts["proxy"] = self.parse_proxy(proxy)
        return pw.chromium.launch(**opts)

    def new_page(self, proxy: Optional[str] = None) -> Page:
        """Create a page with CDP fingerprint override + stealth JS + geo-matching.

        KEY: Sends CDP Emulation.setUserAgentOverride with FULL userAgentMetadata.
        This sets the Sec-CH-UA Client Hints headers that Cloudflare checks.
        Without this, the UA string says "Chrome/158" but the Client Hints
        say "HeadlessChrome" or are missing → instant bot detection.
        """
        if proxy == "auto":
            proxy = "socks5://127.0.0.1:10800"

        sjs = get_stealth_js()
        last_err = None

        for attempt in range(2):
            browser = self._ensure_browser()
            try:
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
                    logger.info("proxy_context timezone=%s locale=%s",
                               geo["timezone"], geo["locale"])
                else:
                    ctx = browser.new_context(
                        user_agent=self.useragent,
                        color_scheme="dark",
                        ignore_https_errors=True,
                        screen={"width": 1920, "height": 1080},
                        viewport={"width": 1280, "height": 800},
                        locale="en-US",
                    )
                ctx.add_init_script(sjs)
                page = ctx.new_page()

                # CRITICAL: CDP Emulation.setUserAgentOverride with full metadata.
                # This is what Botright does — sets the Sec-CH-UA Client Hints
                # that Cloudflare's Turnstile checks. Without it, the browser
                # sends inconsistent headers (UA says Chrome/158 but Client
                # Hints say HeadlessChrome or are missing).
                try:
                    cdp = ctx.new_cdp_session(page)
                    cdp.send("Emulation.setUserAgentOverride", {
                        "userAgent": self.useragent,
                        "acceptLanguage": "en-US",
                        "platform": "Linux x86_64",
                        "userAgentMetadata": _USER_AGENT_METADATA,
                    })
                    # Also set Network.setUserAgentOverride (some checks use this).
                    cdp.send("Network.setUserAgentOverride", {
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
            except Exception as e:
                last_err = e
                logger.warning("new_page_failed attempt=%d error=%s", attempt+1, str(e)[:100])
                self._browser = None
                if self._playwright:
                    try: self._playwright.stop()
                    except: pass
                    self._playwright = None
        raise RuntimeError(f"new_page failed: {last_err}")

    def stop(self):
        if self._browser:
            try: self._browser.close()
            except: pass
            self._browser = None
        if self._playwright:
            try: self._playwright.stop()
            except: pass
            self._playwright = None

    @staticmethod
    def parse_proxy(proxy_url: str) -> dict:
        if not any(proxy_url.startswith(s) for s in
                   ("http://", "https://", "socks5://", "socks5h://")):
            proxy_url = f"http://{proxy_url}"
        p = urlparse(proxy_url)
        if not p.hostname or not p.port:
            raise ValueError(f"invalid proxy: {proxy_url!r}")
        r: Dict[str, str] = {"server": f"{p.scheme}://{p.hostname}:{p.port}"}
        if p.username: r["username"] = unquote(p.username)
        if p.password: r["password"] = unquote(p.password)
        return r
