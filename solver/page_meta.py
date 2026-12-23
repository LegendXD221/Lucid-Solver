"""Fetch Turnstile widget metadata from the target page.

Some Turnstile integrations (e.g. LootLabs/Work.ink gateways) generate a
fresh ``data-cdata`` value and an ``data-action`` value on every page load.
The site's verify endpoint compares the token's embedded cData/action against
the values it generated, so a token rendered without them is rejected even
though Cloudflare issued it.  When the caller omits either field, fetch the
page once with curl and extract the declarative ``.cf-turnstile`` attributes.
"""

from __future__ import annotations

import asyncio
import re
from typing import Dict, Optional

from solver.constants import DEFAULT_UA

_ATTR_RE = {
    "sitekey": re.compile(r"""data-sitekey\s*=\s*["']([^"']+)["']""", re.I),
    "action": re.compile(r"""data-action\s*=\s*["']([^"']*)["']""", re.I),
    "cdata": re.compile(r"""data-cdata\s*=\s*["']([^"']*)["']""", re.I),
    "theme": re.compile(r"""data-theme\s*=\s*["']([^"']*)["']""", re.I),
}


async def fetch_page_meta(
    url: str, proxy: Optional[str] = None, timeout: float = 6.0,
) -> Dict[str, str]:
    """Return declarative Turnstile attributes found in ``url``'s HTML."""
    cmd = [
        "curl", "-sS", "-L", "--compressed",
        "-m", str(max(1.0, timeout)),
        "--max-filesize", "2097152",
        "-A", DEFAULT_UA,
    ]
    if proxy:
        cmd.extend(["-x", proxy])
    cmd.append(url)
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(
            proc.communicate(), timeout=timeout + 1.5,
        )
    except Exception:
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
        return {}
    html = (stdout or b"")[:2_097_152].decode("utf-8", "replace")
    meta: Dict[str, str] = {}
    for key, rx in _ATTR_RE.items():
        m = rx.search(html)
        if m:
            meta[key] = m.group(1)
    return meta
