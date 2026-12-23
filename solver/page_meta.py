"""Fetch Turnstile widget metadata from the target page.

Some Turnstile integrations (e.g. LootLabs/Work.ink gateways) generate a
fresh ``data-cdata`` value and a ``data-action`` value on every page load.
The site's verify endpoint compares the token's embedded cData/action against
the values it generated, so a token rendered without them is rejected even
though Cloudflare issued it.  When the caller omits either field, fetch the
page once over HTTP and extract the declarative ``.cf-turnstile`` attributes.

The fetch uses ``httpx`` from the application's own virtualenv so the solver
does not depend on a ``curl`` binary being installed on the host.
"""

from __future__ import annotations

import re
from typing import Dict, Optional
from urllib.parse import urlparse

import httpx

from solver.constants import DEFAULT_UA

_ATTR_RE = {
    "sitekey": re.compile(r"""data-sitekey\s*=\s*["']([^"']+)["']""", re.I),
    "action": re.compile(r"""data-action\s*=\s*["']([^"']*)["']""", re.I),
    "cdata": re.compile(r"""data-cdata\s*=\s*["']([^"']*)["']""", re.I),
    "theme": re.compile(r"""data-theme\s*=\s*["']([^"']*)["']""", re.I),
}

_MAX_HTML_BYTES = 2_097_152


def _extract_meta(html: str) -> Dict[str, str]:
    meta: Dict[str, str] = {}
    for key, rx in _ATTR_RE.items():
        match = rx.search(html)
        if match:
            meta[key] = match.group(1)
    return meta


async def fetch_page_meta(
    url: str, proxy: Optional[str] = None, timeout: float = 6.0,
) -> Dict[str, str]:
    """Return declarative Turnstile attributes found in ``url``'s HTML."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {}
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    try:
        async with httpx.AsyncClient(
            proxy=proxy,
            follow_redirects=True,
            max_redirects=5,
            timeout=httpx.Timeout(timeout),
            headers=headers,
            trust_env=False,
        ) as client:
            async with client.stream("GET", url) as response:
                if response.status_code >= 400:
                    return {}
                chunks = []
                size = 0
                async for chunk in response.aiter_bytes():
                    remaining = _MAX_HTML_BYTES - size
                    if remaining <= 0:
                        break
                    chunks.append(chunk[:remaining])
                    size += min(len(chunk), remaining)
                raw = b"".join(chunks)
    except Exception:
        return {}
    html = raw.decode("utf-8", "replace")
    return _extract_meta(html)
