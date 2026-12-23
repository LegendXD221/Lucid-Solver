"""Cloudflare managed-challenge and work.ink browser drivers.

Two related jobs share the same browser page:

``clear_cloudflare_challenge``
    Navigate to a URL, wait for a Cloudflare Managed Challenge (Turnstile
    interstitial or checkbox) to clear, and report the final document state
    plus a structured failure reason when it does not.

``drive_workink``
    Once the work.ink app page is behind us, let the page's own JavaScript
    run the work.ink WebSocket protocol.  This module never patches page
    globals: it observes WebSocket frames at the Playwright protocol layer,
    decrypts them out-of-page with the work.ink cipher, and clicks real DOM
    elements through CDP so work.ink's ``querySelectorAll`` patch cannot hide
    the access button.  Captcha checkboxes are clicked like a person would.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger("solver.cloudflare")

_CHALLENGE_TITLE_HINTS = (
    "just a moment",
    "just a second",
    "checking your browser",
    "attention required",
    "verify you are human",
    "please wait",
    "one more step",
    "ddos-guard",
)
_BLOCK_HINTS = (
    "sorry, you have been blocked",
    "error 1020",
    "access denied",
    "you are unable to access",
    "cf-error-details",
    "attention required! | cloudflare",
)
_PROXY_ERROR_HINTS = (
    "err_proxy",
    "err_tunnel",
    "err_socks",
    "err_connection_timed_out",
    "err_connection_refused",
    "err_connection_closed",
    "err_name_not_resolved",
    "err_timed_out",
    "proxy",
)
_WS_KEYS = (
    "FOyWLycLacw35PbZpwK8Q3N6ouw6PBQ2snZHMIDmXrUXoCUXv7XgOiVlrl9NMn2p",
    "FMEB197nMpP8ge1zElwAHAqufR3U7KZ4jIDqBPQzous0k5cUkjQ96994zIM0qSFd",
)
_CLICK_TEXT_RE = re.compile(
    r"(access|continue|unlock|open\s+link|get\s+link|proceed|verify|done|"
    r"skip|no\s+thanks|close|claim|start|download|go\s+to|i\s+understand)",
    re.I,
)
_BUTTON_SELECTORS = (
    ".button.large.accessBtn",
    ".accessBtn",
    "a.button.large",
    "button[data-slot='button']",
    "button",
    "a.button",
    "a[role='button']",
    "[role='button']",
    "button[aria-label]",
)


def redact_proxy(text: str, proxy: Optional[str]) -> str:
    """Remove proxy credentials from a message before logging or returning."""
    if not text:
        return text
    out = text
    if proxy:
        out = out.replace(proxy, "<proxy>")
        try:
            p = urlparse(proxy if "://" in proxy else f"http://{proxy}")
            if p.password:
                out = out.replace(p.password, "<redacted>")
            if p.username:
                out = out.replace(p.username, "<redacted>")
        except Exception:
            pass
    return out


def cookie_strings(cookies: List[Dict[str, Any]], host: str) -> List[str]:
    """Return ``name=value`` pairs applicable to the target host."""
    host = (host or "").lower()
    selected: List[Dict[str, Any]] = []
    for c in cookies:
        dom = (c.get("domain") or "").lower().lstrip(".")
        if not host or not dom or host == dom or host.endswith("." + dom):
            selected.append(c)
    if not selected:
        selected = list(cookies)
    seen = set()
    out: List[str] = []
    for c in selected:
        name = c.get("name")
        if not name:
            continue
        key = name
        if key in seen and name != "cf_clearance":
            continue
        seen.add(key)
        out.append(f"{name}={c.get('value', '')}")
    return out


def cookie_objects(cookies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for c in cookies:
        item = {
            "name": c.get("name", ""),
            "value": c.get("value", ""),
            "domain": c.get("domain", ""),
            "path": c.get("path", "/"),
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", False)),
        }
        if c.get("sameSite") in ("Strict", "Lax", "None"):
            item["sameSite"] = c["sameSite"]
        if c.get("expires") and c.get("expires") > 0:
            item["expires"] = c["expires"]
        out.append(item)
    return out


def cf_clearance_value(cookies: List[Dict[str, Any]], host: str) -> str:
    host = (host or "").lower()
    candidates = [c for c in cookies if c.get("name") == "cf_clearance"]
    if not candidates:
        return ""
    for c in candidates:
        dom = (c.get("domain") or "").lower().lstrip(".")
        if host and (host == dom or host.endswith("." + dom)):
            return str(c.get("value", ""))
    return str(candidates[0].get("value", ""))


def client_hints(meta: Dict[str, Any]) -> Dict[str, str]:
    """Build the Sec-CH-UA header set matching the engine's CDP metadata."""
    meta = meta or {}

    def _brands(items: Any) -> str:
        parts = []
        for item in items or []:
            if isinstance(item, dict):
                parts.append(
                    f'"{item.get("brand", "")}";v="{item.get("version", "")}"'
                )
        return ", ".join(parts)

    brands = _brands(meta.get("brands"))
    full_list = _brands(meta.get("fullVersionList"))
    platform = meta.get("platform", "Linux")
    return {
        "sec-ch-ua": brands,
        "sec-ch-ua-mobile": "?1" if meta.get("mobile") else "?0",
        "sec-ch-ua-platform": f'"{platform}"',
        "sec-ch-ua-platform-version": f'"{meta.get("platformVersion", "")}"',
        "sec-ch-ua-arch": f'"{meta.get("architecture", "x86")}"',
        "sec-ch-ua-bitness": f'"{meta.get("bitness", "64")}"',
        "sec-ch-ua-model": f'"{meta.get("model", "")}"',
        "sec-ch-ua-full-version": f'"{meta.get("fullVersion", "")}"',
        "sec-ch-ua-full-version-list": full_list,
    }


class PageTracker:
    """Passive network/state observer attached before navigation."""

    def __init__(self, target_url: str) -> None:
        self.target_host = (urlparse(target_url).hostname or "").lower()
        self.doc_responses: List[Dict[str, Any]] = []
        self.responses: List[Dict[str, Any]] = []
        self.errors: List[str] = []
        self.data_json: List[Any] = []
        self.app_html: str = ""

    def attach(self, page: Any) -> None:
        page.on("response", self._on_response)
        page.on("requestfailed", self._on_request_failed)
        page.on("pageerror", self._on_page_error)

    def detach(self, page: Any) -> None:
        for event, handler in (
            ("response", self._on_response),
            ("requestfailed", self._on_request_failed),
            ("pageerror", self._on_page_error),
        ):
            try:
                page.remove_listener(event, handler)
            except Exception:
                pass

    def _on_response(self, response: Any) -> None:
        try:
            req = response.request
            is_doc = bool(getattr(req, "is_navigation_request", lambda: False)())
            if not is_doc and getattr(req, "resource_type", "") == "document":
                is_doc = True
            url = response.url
            headers = {}
            try:
                headers = {str(k).lower(): v for k, v in response.headers.items()}
            except Exception:
                pass
            record = {
                "url": url,
                "status": int(response.status),
                "cf_mitigated": headers.get("cf-mitigated", ""),
                "content_type": headers.get("content-type", ""),
                "ts": time.monotonic(),
            }
            if is_doc:
                self.doc_responses.append(record)
                if len(self.doc_responses) > 50:
                    del self.doc_responses[:-50]
            if "/__data.json" in url or "__data.json" in url:
                try:
                    task = asyncio.create_task(self._capture_json(response))
                    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                except Exception:
                    pass
        except Exception:
            pass

    async def _capture_json(self, response: Any) -> None:
        try:
            text = await response.text()
            if len(text) > 2_000_000:
                return
            try:
                payload = json.loads(text)
            except Exception:
                payload = text[:4000]
            self.data_json.append({"url": response.url, "body": payload})
            if len(self.data_json) > 8:
                del self.data_json[:-8]
        except Exception:
            pass

    def _on_request_failed(self, request: Any) -> None:
        try:
            failure = request.failure or ""
            if isinstance(failure, dict):
                failure = failure.get("errorText", "") or str(failure)
            if len(self.errors) < 30:
                self.errors.append(redact_proxy(f"{request.url}: {failure}", None))
        except Exception:
            pass

    def _on_page_error(self, exc: Any) -> None:
        try:
            if len(self.errors) < 30:
                self.errors.append(f"pageerror: {str(exc)[:200]}")
        except Exception:
            pass

    @property
    def last_doc(self) -> Dict[str, Any]:
        return self.doc_responses[-1] if self.doc_responses else {}

    @property
    def doc_error(self) -> str:
        for item in reversed(self.errors):
            low = item.lower()
            if any(hint in low for hint in _PROXY_ERROR_HINTS):
                return item
        return self.errors[-1] if self.errors else ""


# ── work.ink WebSocket cipher (observed from work.ink's own client) ─────────

def _decrypt_hex(hex_text: str, key: str) -> Optional[str]:
    data = (hex_text or "").strip()
    if len(data) < 4 or len(data) % 2 != 0:
        return None
    if not re.fullmatch(r"[0-9a-fA-F]+", data):
        return None
    key_bytes = [ord(ch) & 0xFF for ch in key]
    if not key_bytes:
        return None
    r = int(data[:2], 16)
    out = bytearray()
    for i in range((len(data) - 2) // 2):
        value = int(data[2 + i * 2:4 + i * 2], 16)
        out.append(((value - (i % 8) + 256) % 256) ^ key_bytes[(2 * i + r) % len(key_bytes)])
        r = (19 * r + 29) % 256
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _encrypt_hex(plaintext: str, key: str) -> str:
    key_bytes = [ord(ch) & 0xFF for ch in key]
    body = plaintext.encode("utf-8")
    o = random.randrange(256)
    parts = [f"{o:02x}"]
    for i, byte in enumerate(body):
        enc = ((byte ^ key_bytes[(2 * i + o) % len(key_bytes)]) + (i % 8)) % 256
        parts.append(f"{enc:02x}")
        o = (19 * o + 29) % 256
    return "".join(parts)


def encode_workink_message(message_type: str, payload: Any) -> str:
    """Encode a client message the same way work.ink's page client does."""
    inner = json.dumps(payload, separators=(",", ":"))
    outer = json.dumps(
        {"type": message_type, "payload": _encrypt_hex(inner, _WS_KEYS[1])},
        separators=(",", ":"),
    )
    return _encrypt_hex(outer, _WS_KEYS[0])


def decode_workink_frame(raw: Any) -> Optional[Dict[str, Any]]:
    """Decrypt one work.ink WebSocket frame without touching page JS."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.hex()
    else:
        text = str(raw or "")
    if not text:
        return None
    obj: Any = None
    decrypted = _decrypt_hex(text, _WS_KEYS[0])
    if decrypted is not None:
        try:
            obj = json.loads(decrypted)
        except Exception:
            obj = None
    if obj is None and text.lstrip().startswith("{"):
        try:
            obj = json.loads(text)
        except Exception:
            obj = None
    if not isinstance(obj, dict) or not obj.get("type"):
        return None
    payload = obj.get("payload")
    if isinstance(payload, str) and re.fullmatch(r"[0-9a-fA-F]+", payload):
        inner = _decrypt_hex(payload, _WS_KEYS[1])
        if inner is not None:
            try:
                payload = json.loads(inner)
            except Exception:
                payload = inner
    return {"type": obj.get("type"), "payload": payload}


class WorkInkSession:
    """Observe work.ink WebSockets at the Playwright protocol layer."""

    def __init__(self) -> None:
        self.destination: Optional[str] = None
        self.events: List[Dict[str, Any]] = []
        self.sent_events: List[Dict[str, Any]] = []
        self.ws_urls: List[str] = []
        self.s_lkif: Any = None
        self.gates: List[str] = []
        self._attached = 0

    def attach(self, page: Any) -> None:
        try:
            page.on("websocket", self._on_websocket)
        except Exception:
            pass

    def detach(self, page: Any) -> None:
        try:
            page.remove_listener("websocket", self._on_websocket)
        except Exception:
            pass

    def _on_websocket(self, ws: Any) -> None:
        try:
            url = ws.url
        except Exception:
            url = ""
        self.ws_urls.append(url)
        if "/_api/v2/ws" not in url:
            return
        self._attached += 1

        def on_received(payload: Any) -> None:
            event = decode_workink_frame(payload)
            if not event:
                return
            if len(self.events) < 300:
                self.events.append(event)
            mtype = event.get("type")
            if mtype == "s_lkds":
                body = event.get("payload")
                if isinstance(body, dict):
                    url_value = body.get("url")
                    if isinstance(url_value, str) and url_value:
                        self.destination = url_value
            elif mtype == "s_lkif":
                self.s_lkif = event.get("payload")
            elif mtype in ("s_tstc", "s_sthc", "s_hcok", "s_tsac"):
                self.gates.append(mtype)

        def on_sent(payload: Any) -> None:
            event = decode_workink_frame(payload)
            if not event:
                return
            if len(self.sent_events) < 200:
                self.sent_events.append(event)

        try:
            ws.on("framereceived", on_received)
        except Exception:
            pass
        try:
            ws.on("framesent", on_sent)
        except Exception:
            pass

    def summary(self) -> Dict[str, Any]:
        return {
            "destination": self.destination,
            "event_count": len(self.events),
            "event_types": [e.get("type") for e in self.events[-30:]],
            "gates": self.gates[:40],
            "s_lkif": self.s_lkif,
            "ws_urls": self.ws_urls[-4:],
            "sent_types": [e.get("type") for e in self.sent_events[-20:]],
        }


# ── Browser interaction helpers ─────────────────────────────────────────────

async def human_click(page: Any, x: float, y: float) -> None:
    """Move the real mouse along a short jittered path and click."""
    try:
        jx = random.uniform(8, 28)
        jy = random.uniform(6, 22)
        await page.mouse.move(x - jx, y - jy, steps=random.randint(4, 9))
        await asyncio.sleep(random.uniform(0.04, 0.12))
        await page.mouse.move(x, y, steps=random.randint(5, 11))
        await asyncio.sleep(random.uniform(0.05, 0.15))
        await page.mouse.click(x, y)
    except Exception:
        pass


async def click_captcha_checkboxes(page: Any, click_state: Dict[str, float]) -> int:
    """Click visible Turnstile / hCaptcha checkboxes inside their frames."""
    clicked = 0
    now = time.monotonic()
    try:
        frames = list(page.frames)
    except Exception:
        return 0
    for frame in frames:
        try:
            furl = frame.url or ""
        except Exception:
            continue
        if "challenges.cloudflare.com" not in furl and "hcaptcha.com" not in furl:
            continue
        selectors = ["input[type=checkbox]"]
        if "hcaptcha.com" in furl:
            selectors = ["#checkbox", "div[role=checkbox]", "input[type=checkbox]"]
        for sel in selectors:
            try:
                element = await frame.query_selector(sel)
            except Exception:
                element = None
            if element is None:
                continue
            try:
                box = await element.bounding_box()
            except Exception:
                box = None
            if not box or box.get("width", 0) < 1 or box.get("height", 0) < 1:
                continue
            key = f"{furl.split('?')[0]}|{sel}"
            last = click_state.get(key, 0.0)
            if now - last < 1.6:
                continue
            # The left square is the actual checkbox; the label center is wide.
            width = float(box["width"])
            height = float(box["height"])
            x = float(box["x"]) + min(14.0, max(6.0, width * 0.12))
            if "hcaptcha" in furl:
                x = float(box["x"]) + width / 2
            y = float(box["y"]) + height / 2
            click_state[key] = now
            await human_click(page, x, y)
            clicked += 1
            await asyncio.sleep(0.4)
            break
    return clicked


async def _cdp_clickables(page: Any) -> List[Dict[str, Any]]:
    """Find clickable elements through CDP DOM, bypassing page JS patches."""
    cdp = None
    try:
        cdp = await page.context.new_cdp_session(page)
        doc = await cdp.send("DOM.getDocument", {"depth": 1, "pierce": False})
        root_id = doc.get("root", {}).get("nodeId")
        if not root_id:
            return []
        seen = set()
        found: List[Dict[str, Any]] = []
        for selector in _BUTTON_SELECTORS:
            try:
                result = await cdp.send(
                    "DOM.querySelectorAll",
                    {"nodeId": root_id, "selector": selector},
                )
            except Exception:
                continue
            for ordinal, node_id in enumerate((result.get("nodeIds") or [])[:25]):
                if node_id in seen:
                    continue
                seen.add(node_id)
                try:
                    box = await cdp.send("DOM.getBoxModel", {"nodeId": node_id})
                    model = box.get("model", {})
                    # Use the border quad: the content box excludes asymmetric
                    # padding and its center is not the visual button center.
                    quad = model.get("border") or model.get("content") or []
                    if len(quad) < 8:
                        continue
                    xs = quad[0::2]
                    ys = quad[1::2]
                    width = max(xs) - min(xs)
                    height = max(ys) - min(ys)
                    if width < 8 or height < 8:
                        continue
                    outer_resp = await cdp.send("DOM.getOuterHTML", {"nodeId": node_id})
                    outer = outer_resp.get("outerHTML", "")
                    low = outer.lower()
                    if 'aria-disabled="true"' in low:
                        continue
                    text = re.sub(r"<[^>]+>", " ", outer)
                    text = re.sub(r"\s+", " ", text).strip()[:140]
                    found.append({
                        "selector": selector,
                        "ordinal": ordinal,
                        "text": text,
                        "outer": outer[:240],
                        "x": (min(xs) + max(xs)) / 2.0,
                        "y": (min(ys) + max(ys)) / 2.0,
                        "w": width,
                        "h": height,
                    })
                except Exception:
                    continue
        return found
    except Exception:
        return []
    finally:
        if cdp is not None:
            try:
                await cdp.detach()
            except Exception:
                pass


async def _cdp_click_target(page: Any, candidate: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Scroll the chosen candidate into view and return its fresh click point."""
    cdp = None
    try:
        cdp = await page.context.new_cdp_session(page)
        doc = await cdp.send("DOM.getDocument", {"depth": 1, "pierce": False})
        root_id = doc.get("root", {}).get("nodeId")
        if not root_id:
            return None
        selector = candidate.get("selector") or ""
        try:
            result = await cdp.send(
                "DOM.querySelectorAll",
                {"nodeId": root_id, "selector": selector},
            )
        except Exception:
            return None
        node_ids = (result.get("nodeIds") or [])[:25]
        expected = str(candidate.get("outer") or "")[:120]
        target_id = None
        ordinal = int(candidate.get("ordinal", -1))
        if 0 <= ordinal < len(node_ids):
            node_id = node_ids[ordinal]
            try:
                outer = (
                    await cdp.send("DOM.getOuterHTML", {"nodeId": node_id})
                ).get("outerHTML", "")
                if not expected or outer[:120] == expected:
                    target_id = node_id
            except Exception:
                pass
        if target_id is None:
            for node_id in node_ids:
                try:
                    outer = (
                        await cdp.send("DOM.getOuterHTML", {"nodeId": node_id})
                    ).get("outerHTML", "")
                except Exception:
                    continue
                if not expected or outer[:120] == expected:
                    target_id = node_id
                    break
        if target_id is None:
            return None
        try:
            await cdp.send("DOM.scrollIntoViewIfNeeded", {"nodeId": target_id})
        except Exception:
            return None
        await asyncio.sleep(0.2)
        box = await cdp.send("DOM.getBoxModel", {"nodeId": target_id})
        model = box.get("model", {})
        quad = model.get("border") or model.get("content") or []
        if len(quad) < 8:
            return None
        xs = quad[0::2]
        ys = quad[1::2]
        width = max(xs) - min(xs)
        height = max(ys) - min(ys)
        if width < 8 or height < 8:
            return None
        return {
            "x": (min(xs) + max(xs)) / 2.0,
            "y": (min(ys) + max(ys)) / 2.0,
            "w": width,
            "h": height,
        }
    except Exception:
        return None
    finally:
        if cdp is not None:
            try:
                await cdp.detach()
            except Exception:
                pass


def _pick_click(candidates: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    access = [
        c for c in candidates
        if "accessbtn" in (c.get("selector", "") + c.get("outer", "")).lower()
    ]
    if access:
        return access[0]
    for c in candidates:
        if _CLICK_TEXT_RE.search(c.get("text", "") or ""):
            return c
    return None


# ── Cloudflare managed challenge ────────────────────────────────────────────

def _challenge_page_state(page: Any, tracker: PageTracker, html: str,
                           title: str = "") -> Dict[str, Any]:
    low_title = (title or "").lower()
    low_html = (html or "").lower()
    last_doc = tracker.last_doc
    status = int(last_doc.get("status") or 0)
    cf_mitigated = str(last_doc.get("cf_mitigated") or "").lower()
    challenge_iframe = False
    try:
        for frame in page.frames:
            furl = frame.url or ""
            if "challenges.cloudflare.com" in furl and "/turnstile/" not in furl:
                challenge_iframe = True
                break
            if "/cdn-cgi/challenge-platform/" in furl and "/turnstile/" not in furl:
                challenge_iframe = True
                break
    except Exception:
        pass
    is_challenge_title = any(hint in low_title for hint in _CHALLENGE_TITLE_HINTS)
    is_blocked = (
        any(hint in low_html for hint in _BLOCK_HINTS)
        and len(html or "") < 250_000
        and not is_challenge_title
    )
    page_url = ""
    try:
        page_url = page.url or ""
    except Exception:
        pass
    is_challenge_url = "/cdn-cgi/challenge-platform/" in page_url or "__cf_chl_" in page_url
    has_app_document = (
        status == 200
        and cf_mitigated != "challenge"
        and not is_challenge_title
        and not is_challenge_url
        and not is_blocked
        and len(html or "") > 200
    )
    return {
        "title": title,
        "url": page_url,
        "status": status,
        "cf_mitigated": cf_mitigated,
        "is_challenge_title": is_challenge_title,
        "is_challenge_url": is_challenge_url,
        "challenge_iframe": challenge_iframe,
        "is_blocked": is_blocked,
        "cleared": has_app_document,
    }


async def _page_title(page: Any) -> str:
    try:
        return await page.title()
    except Exception:
        return ""


async def _page_html(page: Any, max_len: Optional[int] = None) -> str:
    try:
        html = await page.content()
    except Exception:
        return ""
    if max_len and len(html) > max_len:
        return html[:max_len]
    return html


# Cheap per-tick probe: reading page.content() on a heavy app page costs tens of
# milliseconds of CPU; this reads only the fields the wait loop needs and the
# full HTML is fetched once when the page actually looks cleared or blocked.
_PROBE_JS = """() => {
    let t = '';
    try { t = document.title || ''; } catch (e) {}
    let rs = '';
    try { rs = document.readyState || ''; } catch (e) {}
    let iframe = false;
    try {
        const frames = document.getElementsByTagName('iframe');
        for (let i = 0; i < frames.length; i++) {
            const s = frames[i].src || '';
            if ((s.indexOf('challenges.cloudflare.com') >= 0
                 || s.indexOf('/cdn-cgi/challenge-platform/') >= 0)
                && s.indexOf('/turnstile/') < 0) {
                iframe = true;
                break;
            }
        }
    } catch (e) {}
    let blocked = false;
    let len = 0;
    try {
        const txt = ((document.body && document.body.innerText) || '').slice(0, 3000).toLowerCase();
        blocked = txt.indexOf('you have been blocked') >= 0
            || txt.indexOf('error 1020') >= 0
            || txt.indexOf('unable to access') >= 0
            || txt.indexOf('access denied') >= 0;
        len = ((document.documentElement && document.documentElement.outerHTML) || '').length;
    } catch (e) {}
    let url = '';
    try { url = String(location.href || ''); } catch (e) {}
    return [t, rs, iframe, blocked, len, url];
}"""


async def clear_cloudflare_challenge(
    page: Any,
    url: str,
    timeout: float,
    tracker: PageTracker,
    *,
    cached_cookies: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Navigate to ``url`` and stay on the page until the challenge clears."""
    started = time.monotonic()
    click_state: Dict[str, float] = {}
    click_count = 0
    loop_count = 0
    goto_error = ""
    if cached_cookies:
        try:
            await page.context.add_cookies(cached_cookies)
        except Exception:
            pass
    try:
        response = await page.goto(
            url,
            wait_until="commit",
            timeout=max(1.0, min(timeout, 25.0)) * 1000,
        )
        if response is not None:
            try:
                headers = {str(k).lower(): v for k, v in response.headers.items()}
                tracker.doc_responses.append({
                    "url": response.url,
                    "status": int(response.status),
                    "cf_mitigated": headers.get("cf-mitigated", ""),
                    "content_type": headers.get("content-type", ""),
                    "ts": time.monotonic(),
                })
            except Exception:
                pass
    except Exception as exc:
        goto_error = redact_proxy(str(exc), None)
        # Proxy/tunnel failures will never clear; fail fast with the reason.
        if any(hint in goto_error.lower() for hint in _PROXY_ERROR_HINTS):
            detail = f"goto_error={goto_error[:240]}"
            logger.warning("challenge_failed error=proxy_exit_error detail=%s", detail)
            return {
                "cleared": False,
                "error": "proxy_exit_error",
                "detail": detail,
                "html": "",
                "title": "",
                "final_url": "",
                "http_status": 0,
                "cf_mitigated": "",
                "clicks": 0,
                "loops": 0,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        # A timeout on commit can still leave a usable challenge page.
        if "timeout" not in goto_error.lower():
            logger.warning("challenge_goto_failed: %s", goto_error[:200])

    deadline = started + max(1.0, timeout)
    last_state: Dict[str, Any] = {}
    html = ""
    probe_errors = 0
    while time.monotonic() < deadline:
        clicks = await click_captcha_checkboxes(page, click_state)
        if clicks:
            click_count += clicks
            loop_count += 1
        probe: Any = None
        try:
            probe = await asyncio.wait_for(page.evaluate(_PROBE_JS), timeout=2.0)
        except Exception:
            probe = None
        if isinstance(probe, (list, tuple)) and len(probe) >= 6:
            probe_errors = 0
            p_title = str(probe[0] or "")
            p_iframe = bool(probe[2])
            p_blocked = bool(probe[3])
            p_len = int(probe[4] or 0)
            p_url = str(probe[5] or "")
            last_doc = tracker.last_doc
            p_status = int(last_doc.get("status") or 0)
            p_cf = str(last_doc.get("cf_mitigated") or "").lower()
            low_title = p_title.lower()
            is_ch_title = any(hint in low_title for hint in _CHALLENGE_TITLE_HINTS)
            is_ch_url = (
                "/cdn-cgi/challenge-platform/" in p_url or "__cf_chl_" in p_url
            )
            looks_clear = (
                p_status == 200
                and p_cf != "challenge"
                and not is_ch_title
                and not is_ch_url
                and not p_iframe
                and not p_blocked
                and p_len > 200
            )
            if looks_clear or p_blocked:
                html = await _page_html(page)
                title = p_title or await _page_title(page)
                state = _challenge_page_state(page, tracker, html, title)
                last_state = state
                if state["cleared"]:
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    logger.info(
                        "challenge_cleared elapsed_ms=%d clicks=%d loops=%d status=%s",
                        elapsed_ms, click_count, loop_count, state.get("status"),
                    )
                    return {
                        "cleared": True,
                        "error": "",
                        "detail": "",
                        "html": html,
                        "title": title,
                        "final_url": state.get("url", ""),
                        "http_status": state.get("status", 0),
                        "cf_mitigated": state.get("cf_mitigated", ""),
                        "clicks": click_count,
                        "loops": loop_count,
                        "elapsed_ms": elapsed_ms,
                    }
                if state["is_blocked"]:
                    return {
                        "cleared": False,
                        "error": "cf_block_page",
                        "detail": (
                            f"title={title[:80]!r} status={state.get('status')} "
                            f"cf_mitigated={state.get('cf_mitigated')!r} "
                            f"url={state.get('url','')[:160]}"
                        ),
                        "html": html,
                        "title": title,
                        "final_url": state.get("url", ""),
                        "http_status": state.get("status", 0),
                        "cf_mitigated": state.get("cf_mitigated", ""),
                        "clicks": click_count,
                        "loops": loop_count,
                        "elapsed_ms": int((time.monotonic() - started) * 1000),
                    }
        else:
            probe_errors += 1
            if probe_errors >= 4:
                # Evaluate keeps failing (cross-process navigation); fall back
                # to the heavier content read so the loop still makes progress.
                html = await _page_html(page)
                title = await _page_title(page)
                state = _challenge_page_state(page, tracker, html, title)
                last_state = state
                if state["cleared"]:
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    logger.info(
                        "challenge_cleared elapsed_ms=%d clicks=%d loops=%d status=%s",
                        elapsed_ms, click_count, loop_count, state.get("status"),
                    )
                    return {
                        "cleared": True,
                        "error": "",
                        "detail": "",
                        "html": html,
                        "title": title,
                        "final_url": state.get("url", ""),
                        "http_status": state.get("status", 0),
                        "cf_mitigated": state.get("cf_mitigated", ""),
                        "clicks": click_count,
                        "loops": loop_count,
                        "elapsed_ms": elapsed_ms,
                    }
                if state["is_blocked"]:
                    return {
                        "cleared": False,
                        "error": "cf_block_page",
                        "detail": (
                            f"title={title[:80]!r} status={state.get('status')} "
                            f"cf_mitigated={state.get('cf_mitigated')!r} "
                            f"url={state.get('url','')[:160]}"
                        ),
                        "html": html,
                        "title": title,
                        "final_url": state.get("url", ""),
                        "http_status": state.get("status", 0),
                        "cf_mitigated": state.get("cf_mitigated", ""),
                        "clicks": click_count,
                        "loops": loop_count,
                        "elapsed_ms": int((time.monotonic() - started) * 1000),
                    }
                probe_errors = 0
        await asyncio.sleep(0.12)

    cookies: List[Dict[str, Any]] = []
    try:
        cookies = await page.context.cookies()
    except Exception:
        pass
    host = urlparse(url).hostname or ""
    clearance = cf_clearance_value(cookies, host)
    title = last_state.get("title", "") or await _page_title(page)
    detail_parts = [
        f"timeout_s={timeout:.0f}",
        f"http_status={last_state.get('status', 0)}",
        f"cf_mitigated={last_state.get('cf_mitigated', '') or 'none'}",
        f"clearance={'yes' if clearance else 'no'}",
        f"clicks={click_count}",
        f"loops={loop_count}",
        f"title={title[:80]!r}",
        f"url={last_state.get('url', '')[:160]}",
    ]
    if goto_error:
        detail_parts.append(f"goto_error={goto_error[:160]}")
    if tracker.doc_error:
        detail_parts.append(f"net_error={tracker.doc_error[:160]}")
    detail = " ".join(detail_parts)
    low_detail = f"{goto_error} {tracker.doc_error}".lower()
    if goto_error and any(hint in low_detail for hint in _PROXY_ERROR_HINTS):
        error = "proxy_exit_error"
    elif clearance:
        error = "challenge_clearance_loop"
    else:
        error = "challenge_timeout"
    logger.warning(
        "challenge_failed error=%s detail=%s",
        error, redact_proxy(detail, None),
    )
    return {
        "cleared": False,
        "error": error,
        "detail": detail,
        "html": html,
        "title": title,
        "final_url": last_state.get("url", ""),
        "http_status": last_state.get("status", 0),
        "cf_mitigated": last_state.get("cf_mitigated", ""),
        "clicks": click_count,
        "loops": loop_count,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


# ── work.ink in-page driver ─────────────────────────────────────────────────

async def _workink_auth_gate(page: Any) -> Dict[str, Any]:
    """Detect the Work.ink sign-in modal without touching patched globals."""
    js = """() => {
        const body = ((document.body && document.body.innerText) || '')
            .replace(/\\s+/g, ' ').trim();
        const modals = typeof document.getElementsByClassName === 'function'
            ? document.getElementsByClassName('main-modal') : [];
        if (!modals || !modals.length) {
            return {required: false, modalCount: 0, body: body.slice(0, 160)};
        }
        const modal = modals[0];
        const text = ((modal.innerText || body || '') + '')
            .replace(/\\s+/g, ' ').trim();
        const low = text.toLowerCase();
        const required = low.includes('sign in')
            || low.includes('log in to use work.ink premium')
            || low.includes('continue with email')
            || low.includes('verification code');
        return {required, text: text.slice(0, 200), modalCount: modals.length};
    }"""
    try:
        result = await page.evaluate(js)
    except Exception as exc:
        return {"required": False, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}
    if isinstance(result, dict) and result.get("required"):
        return {
            "required": True,
            "text": str(result.get("text") or "")[:200],
        }
    return {
        "required": False,
        "error": "",
        "modal_count": int(result.get("modalCount") or 0) if isinstance(result, dict) else 0,
        "body": str(result.get("body") or "")[:160] if isinstance(result, dict) else "",
    }


async def drive_workink(
    page: Any,
    timeout: float,
    tracker: PageTracker,
    session: WorkInkSession,
) -> Dict[str, Any]:
    """Let work.ink's own page run; click real UI and wait for s_lkds.url."""
    started = time.monotonic()
    deadline = started + max(1.0, timeout)
    click_state: Dict[str, float] = {}
    last_click_at = 0.0
    last_click_sig = ""
    last_gate_check = 0.0
    auth_required = False
    auth_detail = ""
    clicks = 0
    app_html = ""
    final_url = ""
    last_candidates: List[Dict[str, Any]] = []

    while time.monotonic() < deadline:
        if session.destination:
            break
        await click_captcha_checkboxes(page, click_state)

        # Capture the work.ink app HTML once, before any redirect.
        try:
            current_url = page.url or ""
        except Exception:
            current_url = ""
        host = (urlparse(current_url).hostname or "").lower()
        if "work.ink" in host:
            final_url = current_url
            if not app_html:
                app_html = await _page_html(page)
            now = time.monotonic()
            if now - last_gate_check >= 0.5:
                last_gate_check = now
                gate = await _workink_auth_gate(page)
                if gate.get("required"):
                    auth_required = True
                    auth_detail = str(gate.get("text") or "")[:200]
                    app_html = await _page_html(page)
                    logger.info(
                        "workink_auth_gate detail=%s",
                        redact_proxy(auth_detail, None),
                    )
                    break
                if gate.get("error"):
                    logger.info(
                        "workink_auth_gate_error err=%s",
                        redact_proxy(str(gate.get("error") or ""), None)[:160],
                    )
                elif "value your privacy" in str(gate.get("body") or "").lower():
                    consent = await _cdp_clickables(page)
                    agree = None
                    for item in consent:
                        low = str(item.get("text") or "").lower()
                        if low in ("agree", "accept", "accept all", "consent",
                                   "i agree", "allow all"):
                            agree = item
                            break
                    if agree is not None:
                        point = await _cdp_click_target(page, agree)
                        if point is not None:
                            logger.info(
                                "workink_consent_click text=%r pos=%.0f,%.0f",
                                str(agree.get("text") or "")[:40],
                                point["x"], point["y"],
                            )
                            await human_click(page, point["x"], point["y"])
                            clicks += 1
                            await asyncio.sleep(0.4)
                            continue

        # If the page navigated to the destination itself, honour it.
        if current_url.startswith(("http://", "https://")) and "work.ink" not in host:
            if "challenges.cloudflare.com" not in host and "cdn-cgi" not in current_url:
                if not session.destination:
                    session.destination = current_url
                final_url = current_url
                break
        # Also check popups / other tabs in the same context.
        try:
            for p in page.context.pages:
                if p is page:
                    continue
                purl = p.url or ""
                if purl.startswith(("http://", "https://")) and "work.ink" not in purl:
                    session.destination = session.destination or purl
                    final_url = final_url or purl
            if session.destination:
                break
        except Exception:
            pass

        now = time.monotonic()
        if now - last_click_at > 1.4:
            candidates = await _cdp_clickables(page)
            last_candidates = candidates
            candidate = _pick_click(candidates)
            if candidate is not None:
                point = await _cdp_click_target(page, candidate)
                if point is None:
                    await asyncio.sleep(0.25)
                    continue
                sig = f"{candidate.get('text','')}|{int(point['x'])}|{int(point['y'])}"
                if sig != last_click_sig or now - last_click_at > 5.0:
                    logger.info(
                        "workink_click text=%r selector=%s pos=%.0f,%.0f",
                        candidate.get("text", "")[:60],
                        candidate.get("selector", ""),
                        point["x"],
                        point["y"],
                    )
                    await human_click(page, point["x"], point["y"])
                    clicks += 1
                    last_click_at = time.monotonic()
                    last_click_sig = sig
                    await asyncio.sleep(0.5)
                    continue
        await asyncio.sleep(0.25)

    elapsed_ms = int((time.monotonic() - started) * 1000)
    destination = session.destination
    ok = bool(destination)
    if not app_html:
        app_html = await _page_html(page)
    if not final_url:
        try:
            final_url = page.url or ""
        except Exception:
            final_url = ""
    if ok:
        reason = "unlocked"
        detail = ""
    elif auth_required:
        reason = "workink_auth_required"
        detail = "Work.ink sign-in modal requires a customer session token: " + auth_detail
    else:
        reason = "workink_timeout"
        detail = ""
    summary = session.summary()
    logger.info(
        "workink_driver_done ok=%s reason=%s elapsed_ms=%d clicks=%d events=%d gates=%s",
        ok, reason, elapsed_ms, clicks, summary.get("event_count", 0), summary.get("gates"),
    )
    return {
        "ok": ok,
        "destination": destination,
        "verdict": {
            "unlocked": ok,
            "destination": destination,
            "reason": reason,
            "authRequired": auth_required,
        },
        "html": app_html,
        "final_url": final_url,
        "elapsed_ms": elapsed_ms,
        "clicks": clicks,
        "ws": summary,
        "data_json": tracker.data_json[-4:],
        "candidates": [
            {"text": c.get("text", ""), "selector": c.get("selector", "")}
            for c in last_candidates[-8:]
        ],
        "authRequired": auth_required,
        "detail": detail,
        "error": "" if ok else reason,
    }
