"""Token cache with TTL — repeated solves return instantly.

Cloudflare Turnstile tokens are valid for ~300 seconds (5 minutes).
If the same sitekey + url + widget options combination is requested within
that window, we return the cached token instead of touching the browser.

Cache key: ``sitekey:url:widget_type[:a=action][:c=cdata]``

The action and cdata are part of the key because Turnstile binds them into
the token; a token minted for one action must never answer another.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional

# Turnstile tokens are valid for ~300 seconds. We cache for 280s to
# leave a safety margin.
DEFAULT_TTL = 280
DEFAULT_MAXSIZE = 1024


@dataclass
class CacheEntry:
    token: str
    useragent: str
    timestamp: float
    elapsed_ms: int


class TokenCache:
    """Thread-safe token cache with TTL expiry and a size ceiling."""

    def __init__(self, ttl: int = DEFAULT_TTL, maxsize: int = DEFAULT_MAXSIZE) -> None:
        self._ttl = ttl
        self._maxsize = maxsize
        self._lock = threading.Lock()
        self._cache: Dict[str, CacheEntry] = {}
        self._hits = 0
        self._misses = 0

    def _key(self, sitekey: str, url: str, widget_type: str,
             action: Optional[str] = None, cdata: Optional[str] = None) -> str:
        key = f"{sitekey}:{url}:{widget_type}"
        if action:
            key += f":a={action}"
        if cdata:
            key += f":c={cdata}"
        return key

    def get(self, sitekey: str, url: str, widget_type: str,
            action: Optional[str] = None, cdata: Optional[str] = None) -> Optional[CacheEntry]:
        """Return a cached entry if it exists and hasn't expired."""
        key = self._key(sitekey, url, widget_type, action, cdata)
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                self._misses += 1
                return None
            if time.time() - entry.timestamp > self._ttl:
                del self._cache[key]
                self._misses += 1
                return None
            self._hits += 1
            return entry

    def put(self, sitekey: str, url: str, widget_type: str,
            token: str, useragent: str, elapsed_ms: int,
            action: Optional[str] = None, cdata: Optional[str] = None) -> None:
        """Store a solved token in the cache."""
        key = self._key(sitekey, url, widget_type, action, cdata)
        with self._lock:
            if len(self._cache) >= self._maxsize and key not in self._cache:
                # Drop expired entries first; if still full, evict the oldest.
                now = time.time()
                for k in [k for k, v in self._cache.items() if now - v.timestamp > self._ttl]:
                    del self._cache[k]
                if len(self._cache) >= self._maxsize:
                    oldest = min(self._cache, key=lambda k: self._cache[k].timestamp)
                    del self._cache[oldest]
            self._cache[key] = CacheEntry(
                token=token,
                useragent=useragent,
                timestamp=time.time(),
                elapsed_ms=elapsed_ms,
            )

    def pop(self, sitekey: str, url: str, widget_type: str,
            action: Optional[str] = None, cdata: Optional[str] = None) -> None:
        """Remove an entry (used when a cached token is rejected downstream)."""
        key = self._key(sitekey, url, widget_type, action, cdata)
        with self._lock:
            self._cache.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def stats(self) -> dict:
        with self._lock:
            total = self._hits + self._misses
            return {
                "size": len(self._cache),
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": round(self._hits / total * 100, 1) if total else 0.0,
                "ttl_seconds": self._ttl,
                "maxsize": self._maxsize,
            }
