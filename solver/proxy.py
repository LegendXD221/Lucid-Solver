"""Proxy pool management for the Turnstile solver.

Loads proxies from ``PROXY_LIST`` (comma separated) or ``proxies.txt`` first;
when empty, a validated pool is kept in a JSON state file and refreshed daily
from the public ProxMint feeds.

The pool runs health checks off the request path and exposes an O(1)
``rotate()`` for per-request round-robin selection.  Dead proxies are pruned
by background validation and by network-failure reports from solve paths.

Supported schemes: ``http://``, ``https://``, ``socks5://``, ``socks5h://``.
Proxies may carry credentials in the ``scheme://user:pass@host:port`` form.

CLI: ``python -m solver.proxy --refresh`` runs one full refresh and prints stats.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger("solver.proxy")

_VALID_SCHEMES = ("http://", "https://", "socks5://", "socks5h://")

DEFAULT_SOURCES = (
    "https://proxmint.com/api/free-proxies?protocol=http&anonymity=elite",
    "https://proxmint.com/api/free-proxies?protocol=https&anonymity=elite",
    "https://proxmint.com/api/free-proxies?protocol=socks5&anonymity=elite",
)

_DEFAULT_GEO = {
    "timezone": "America/New_York",
    "latitude": 40.7128,
    "longitude": -74.0060,
    "locale": "en-US",
}
_LOCALE_MAP = {
    "US": "en-US", "GB": "en-GB", "DE": "de-DE", "FR": "fr-FR",
    "NL": "nl-NL", "CA": "en-CA", "AU": "en-AU", "JP": "ja-JP",
    "BR": "pt-BR", "MX": "es-MX", "ES": "es-ES", "IT": "it-IT",
    "IN": "en-IN", "SG": "en-SG", "KR": "ko-KR", "VN": "vi-VN",
    "PL": "pl-PL", "RU": "ru-RU", "UA": "uk-UA", "TR": "tr-TR",
    "ID": "id-ID", "PH": "en-PH", "TH": "th-TH", "AR": "es-AR",
    "CO": "es-CO", "CL": "es-CL", "RO": "ro-RO", "MD": "ro-MD",
}

# Shared memory cache of proxy egress geolocation.  Populated during pool
# validation so request-time context creation never performs network I/O.
_GEO_CACHE: Dict[str, Dict[str, Any]] = {}
_GEO_LOCK = threading.Lock()


def _server_key(proxy_url: str) -> str:
    """Return ``scheme://host:port`` without credentials for cache keys."""
    try:
        p = urlparse(_normalize(proxy_url))
        if p.hostname and p.port:
            return f"{p.scheme}://{p.hostname}:{p.port}"
    except Exception:
        pass
    return proxy_url.strip()


def _host_key(proxy_url: str) -> str:
    try:
        p = urlparse(_normalize(proxy_url))
        if p.hostname:
            return p.hostname
    except Exception:
        pass
    return ""


def remember_proxy_geo(proxy_url: str, geo: Dict[str, Any]) -> None:
    """Cache geo info for the proxy server (and its host as fallback)."""
    with _GEO_LOCK:
        _GEO_CACHE[_server_key(proxy_url)] = dict(geo)
        host = _host_key(proxy_url)
        if host:
            _GEO_CACHE[f"host:{host}"] = dict(geo)


def get_cached_geo(proxy_server: str) -> Optional[Dict[str, Any]]:
    """Return cached geo info for ``proxy_server`` or ``None``."""
    key = _server_key(proxy_server)
    host = _host_key(proxy_server)
    with _GEO_LOCK:
        geo = _GEO_CACHE.get(key)
        if geo is None and host:
            geo = _GEO_CACHE.get(f"host:{host}")
        return dict(geo) if geo is not None else None


def _geo_from_ipinfo(data: Dict[str, Any]) -> Dict[str, Any]:
    country = str(data.get("country") or "").upper()
    locale = _LOCALE_MAP.get(country, "en-US")
    lat, lon = _DEFAULT_GEO["latitude"], _DEFAULT_GEO["longitude"]
    loc = str(data.get("loc") or "")
    if "," in loc:
        try:
            a, b = loc.split(",", 1)
            lat, lon = float(a), float(b)
        except (TypeError, ValueError):
            pass
    tz = str(data.get("timezone") or _DEFAULT_GEO["timezone"])
    return {
        "timezone": tz,
        "latitude": lat,
        "longitude": lon,
        "locale": locale,
    }


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _normalize(proxy: str) -> str:
    proxy = (proxy or "").strip()
    if not proxy:
        return ""
    # Allow bare ``host:port`` entries to be treated as HTTP proxies.
    if not any(proxy.startswith(s) for s in _VALID_SCHEMES):
        proxy = f"http://{proxy}"
    return proxy


def _redact(proxy: str) -> str:
    """Hide credentials in logs but keep scheme/host/port visible."""
    try:
        p = urlparse(proxy)
        if p.username or p.password:
            host = p.hostname or ""
            port = f":{p.port}" if p.port else ""
            return f"{p.scheme}://***@{host}{port}"
    except Exception:
        pass
    return proxy


def _load_from_env() -> List[str]:
    raw = os.getenv("PROXY_LIST", "").strip()
    if not raw:
        return []
    proxies = [_normalize(p) for p in raw.split(",") if p.strip()]
    return [p for p in proxies if p]


def _load_from_file(path: Path) -> List[str]:
    if not path.is_file():
        return []
    proxies: List[str] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception:
        return []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        normalized = _normalize(line)
        if normalized:
            proxies.append(normalized)
    return proxies


def _proxy_scheme(url: str) -> str:
    try:
        return urlparse(url).scheme.lower()
    except Exception:
        return ""


class ProxyManager:
    """Validated rotating proxy pool with daily refresh and dead pruning."""

    def __init__(self, proxies: Optional[Iterable[str]] = None,
                 proxies_file: Optional[str | Path] = None,
                 sources: Optional[Iterable[str]] = None,
                 state_file: Optional[str | Path] = None) -> None:
        self._lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self._index = 0
        self._entries: List[Dict[str, Any]] = []
        self._by_url: Dict[str, Dict[str, Any]] = {}
        self._proxies_file = Path(proxies_file or os.getenv("PROXIES_FILE", "proxies.txt"))
        raw_state = state_file or os.getenv("PROXY_POOL_STATE", "proxy_pool.json")
        state_path = Path(raw_state)
        if not state_path.is_absolute():
            state_path = Path(__file__).resolve().parent.parent / state_path
        self._state_file = state_path
        raw_sources = os.getenv("PROXY_SOURCES", "").strip()
        if sources is not None:
            self._sources = [s.strip() for s in sources if s and s.strip()]
        elif raw_sources:
            self._sources = [s.strip() for s in raw_sources.split(",") if s.strip()]
        else:
            self._sources = list(DEFAULT_SOURCES)

        self._enabled = _env_bool("PROXY_POOL_ENABLED", True)
        self._refresh_s = max(300.0, _env_float("PROXY_REFRESH_S", 86400.0))
        self._check_interval_s = max(
            60.0, _env_float("PROXY_CHECK_INTERVAL_S", 3600.0)
        )
        self._check_timeout_s = max(2.0, _env_float("PROXY_CHECK_TIMEOUT_S", 7.0))
        self._max_latency_ms = max(
            1000.0, _env_float("PROXY_MAX_LATENCY_MS", 10000.0)
        )
        self._workers = max(2, _env_int("PROXY_CHECK_WORKERS", 24))
        self._fail_threshold = max(1, _env_int("PROXY_FAIL_THRESHOLD", 2))
        self._max_pool = max(1, _env_int("PROXY_POOL_MAX", 80))
        self._min_pool = max(0, _env_int("PROXY_POOL_MIN", 5))
        self._max_candidates = max(8, _env_int("PROXY_CHECK_MAX_CANDIDATES", 180))
        self._refresh_guard_s = max(
            30.0, _env_float("PROXY_REFRESH_MIN_INTERVAL_S", 120.0)
        )

        self._last_refresh_ok = 0.0
        self._last_refresh_attempt = 0.0
        self._last_health_check = 0.0
        self._last_refresh_error = ""
        self._refreshing = False
        self._stats = {
            "fetched": 0,
            "checked": 0,
            "alive": 0,
            "dead": 0,
            "pruned": 0,
            "failures_reported": 0,
        }
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started = False

        if proxies is not None:
            self._set_entries([_normalize(p) for p in proxies if p and p.strip()])
        else:
            initial = _load_from_env()
            if not initial:
                initial = _load_from_file(self._proxies_file)
            if initial:
                self._set_entries(initial)
            else:
                self._load_state()
        logger.info(
            "proxy_manager_initialized count=%d state_file=%s enabled=%s",
            len(self._entries), str(self._state_file), self._enabled,
        )

    # ------------------------------------------------------------------ #
    # Internal state helpers
    # ------------------------------------------------------------------ #
    def _new_entry(self, url: str, **meta: Any) -> Dict[str, Any]:
        url = _normalize(url)
        geo = meta.get("geo") or {}
        entry: Dict[str, Any] = {
            "url": url,
            "latency_ms": int(meta.get("latency_ms") or 0),
            "ip": str(meta.get("ip") or ""),
            "country": str(meta.get("country") or ""),
            "checked_at": float(meta.get("checked_at") or 0.0),
            "fails": int(meta.get("fails") or 0),
            "last_error": str(meta.get("last_error") or ""),
        }
        if geo:
            entry["geo"] = dict(geo)
        return entry

    def _set_entries(self, urls: Iterable[str], meta_by_url: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        meta_by_url = meta_by_url or {}
        entries: List[Dict[str, Any]] = []
        seen = set()
        for raw in urls:
            url = _normalize(raw)
            if not url or url in seen:
                continue
            seen.add(url)
            entries.append(self._new_entry(url, **(meta_by_url.get(url) or {})))
            geo = entries[-1].get("geo")
            if geo:
                remember_proxy_geo(url, geo)
        with self._lock:
            self._entries = entries
            self._by_url = {e["url"]: e for e in entries}
            self._index = 0

    def _load_state(self) -> None:
        path = self._state_file
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("proxy_state_load_failed: %s", str(exc)[:120])
            return
        rows = data.get("proxies") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return
        urls: List[str] = []
        meta: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            if isinstance(row, str):
                url = _normalize(row)
                if url:
                    urls.append(url)
                continue
            if not isinstance(row, dict):
                continue
            url = _normalize(str(row.get("url") or ""))
            if not url:
                continue
            urls.append(url)
            m = dict(row)
            m.pop("url", None)
            meta[url] = m
        if urls:
            self._set_entries(urls, meta)
            self._last_refresh_ok = float(
                data.get("refreshed_at")
                or max((e.get("checked_at", 0.0) for e in self._entries), default=0.0)
                or 0.0
            )
            self._last_health_check = self._last_refresh_ok
            self._stats["alive"] = len(self._entries)
            logger.info(
                "proxy_state_loaded count=%d age_s=%d",
                len(self._entries),
                int(max(0.0, time.time() - self._last_refresh_ok)),
            )

    def _save_state(self) -> None:
        try:
            with self._lock:
                payload = {
                    "refreshed_at": self._last_refresh_ok,
                    "updated_at": time.time(),
                    "proxies": [dict(e) for e in self._entries],
                }
            path = self._state_file
            if path.parent and not path.parent.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:
            logger.warning("proxy_state_save_failed: %s", str(exc)[:120])

    # ------------------------------------------------------------------ #
    # Loading / mutation (backwards-compatible API)
    # ------------------------------------------------------------------ #
    def reload(self) -> None:
        """Re-read the pool from env/file without losing the current index."""
        new_pool = _load_from_env()
        if not new_pool:
            new_pool = _load_from_file(self._proxies_file)
        if new_pool:
            self._set_entries(new_pool)
        logger.info("proxy_pool_reloaded count=%d", len(self))

    def add(self, proxy: str) -> None:
        normalized = _normalize(proxy)
        if not normalized:
            return
        with self._lock:
            if normalized not in self._by_url:
                entry = self._new_entry(normalized)
                self._entries.append(entry)
                self._by_url[normalized] = entry

    def remove(self, proxy: str) -> None:
        normalized = _normalize(proxy)
        with self._lock:
            entry = self._by_url.pop(normalized, None)
            if entry is not None:
                try:
                    self._entries.remove(entry)
                except ValueError:
                    pass
                if self._index >= len(self._entries):
                    self._index = 0

    # ------------------------------------------------------------------ #
    # Access
    # ------------------------------------------------------------------ #
    def rotate(self) -> Optional[str]:
        """Return the next proxy in round-robin order, or None if empty."""
        with self._lock:
            if not self._entries:
                return None
            proxy = self._entries[self._index % len(self._entries)]["url"]
            self._index = (self._index + 1) % len(self._entries)
            return proxy

    def random(self) -> Optional[str]:
        import random as _random
        with self._lock:
            if not self._entries:
                return None
            return _random.choice(self._entries)["url"]

    def all(self) -> List[str]:
        with self._lock:
            return [e["url"] for e in self._entries]

    def get_entry(self, proxy: str) -> Optional[Dict[str, Any]]:
        url = _normalize(proxy)
        with self._lock:
            entry = self._by_url.get(url)
            return dict(entry) if entry else None

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __contains__(self, proxy: str) -> bool:
        return _normalize(proxy) in self.all()

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<ProxyManager count={len(self)} idx={self._index}>"

    # ------------------------------------------------------------------ #
    # Failure feedback from solve paths
    # ------------------------------------------------------------------ #
    def report_success(self, proxy: Optional[str]) -> None:
        if not proxy:
            return
        with self._lock:
            entry = self._by_url.get(_normalize(proxy))
            if entry is not None:
                entry["fails"] = 0
                entry["last_error"] = ""

    def report_failure(self, proxy: Optional[str], reason: str = "") -> None:
        if not proxy:
            return
        url = _normalize(proxy)
        removed = False
        with self._lock:
            entry = self._by_url.get(url)
            if entry is None:
                return
            entry["fails"] = int(entry.get("fails") or 0) + 1
            entry["last_error"] = str(reason or "solve_failed")[:160]
            self._stats["failures_reported"] += 1
            if entry["fails"] >= self._fail_threshold:
                self._by_url.pop(url, None)
                try:
                    self._entries.remove(entry)
                except ValueError:
                    pass
                if self._index >= len(self._entries):
                    self._index = 0
                removed = True
                self._stats["pruned"] += 1
                logger.warning(
                    "proxy_pruned url=%s fails=%d reason=%s",
                    _redact(url), entry["fails"], entry["last_error"],
                )
        if removed:
            self._save_state()
            if len(self) < self._min_pool:
                self.request_refresh()

    # ------------------------------------------------------------------ #
    # Validation
    # ------------------------------------------------------------------ #
    def _check_proxy(self, proxy_url: str, timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Validate one proxy through curl; returns entry metadata or None."""
        timeout = self._check_timeout_s if timeout is None else timeout
        curl = shutil.which("curl")
        if not curl:
            return None
        cmd = [
            curl, "-sS", "-m", f"{timeout:.1f}",
            "--connect-timeout", f"{min(4.0, timeout):.1f}",
            "-x", proxy_url,
            "-A", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36",
            "-H", "Accept: application/json",
            "https://ipinfo.io/json",
        ]
        t0 = time.monotonic()
        try:
            cp = subprocess.run(
                cmd, capture_output=True, timeout=timeout + 2.0,
            )
        except Exception:
            return None
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if cp.returncode != 0:
            return None
        try:
            data = json.loads(cp.stdout.decode("utf-8", "replace"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        ip = str(data.get("ip") or "").strip()
        if not ip or data.get("bogon"):
            return None
        if elapsed_ms > self._max_latency_ms:
            return None
        geo = _geo_from_ipinfo(data)
        return {
            "latency_ms": elapsed_ms,
            "ip": ip,
            "country": str(data.get("country") or "").upper(),
            "checked_at": time.time(),
            "geo": geo,
        }

    def _validate_many(self, urls: List[str]) -> Tuple[List[Dict[str, Any]], int, int]:
        """Validate proxies concurrently; returns (entries, alive_count, dead_count)."""
        if not urls:
            return [], 0, 0
        results: Dict[str, Dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=min(self._workers, len(urls))) as ex:
            futures = {ex.submit(self._check_proxy, u): u for u in urls}
            for fut, url in futures.items():
                try:
                    meta = fut.result()
                except Exception:
                    meta = None
                if meta is not None:
                    results[url] = meta
        entries: List[Dict[str, Any]] = []
        for url in urls:
            meta = results.get(url)
            if not meta:
                continue
            entry = self._new_entry(url, **meta)
            entries.append(entry)
            remember_proxy_geo(url, meta["geo"])
        entries.sort(key=lambda e: int(e.get("latency_ms") or 999999))
        if len(entries) > self._max_pool:
            entries = entries[: self._max_pool]
        return entries, len(results), len(urls) - len(results)

    # ------------------------------------------------------------------ #
    # Fetch sources
    # ------------------------------------------------------------------ #
    def _fetch_source(self, source: str) -> List[Tuple[str, int]]:
        """Fetch one ProxMint-compatible JSON feed; returns [(url, hint_latency)]."""
        try:
            req = urllib.request.Request(
                source,
                headers={
                    "User-Agent": "lucid-proxy-pool/1.0",
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            logger.warning("proxy_source_failed source=%s error=%s", source, str(exc)[:120])
            return []
        rows = data.get("rows") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return []
        out: List[Tuple[str, int]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            proto = str(row.get("protocol") or "").strip().lower()
            if proto not in ("http", "https", "socks5"):
                continue
            ip = str(row.get("ip") or "").strip()
            port = row.get("port")
            if not ip or port is None:
                continue
            try:
                port_i = int(port)
            except (TypeError, ValueError):
                continue
            if not (1 <= port_i <= 65535):
                continue
            scheme = "socks5" if proto == "socks5" else proto
            url = f"{scheme}://{ip}:{port_i}"
            try:
                hint = int(row.get("latencyMs") or 9999)
            except (TypeError, ValueError):
                hint = 9999
            out.append((url, hint))
        return out

    def _fetch_all_sources(self) -> List[Tuple[str, int]]:
        candidates: Dict[str, int] = {}
        with ThreadPoolExecutor(max_workers=min(4, max(1, len(self._sources)))) as ex:
            futures = [ex.submit(self._fetch_source, s) for s in self._sources]
            for fut in futures:
                try:
                    rows = fut.result()
                except Exception:
                    rows = []
                for url, hint in rows:
                    prev = candidates.get(url)
                    if prev is None or hint < prev:
                        candidates[url] = hint
        return sorted(candidates.items(), key=lambda kv: (kv[1], kv[0]))

    # ------------------------------------------------------------------ #
    # Refresh / health loops
    # ------------------------------------------------------------------ #
    def refresh_now(self, include_existing: bool = True) -> Dict[str, Any]:
        """Fetch fresh feeds, validate concurrently, replace the live pool."""
        if not self._enabled:
            return self.stats()
        if not self._refresh_lock.acquire(blocking=False):
            return self.stats()
        try:
            self._refreshing = True
            self._last_refresh_attempt = time.time()
            fetched = self._fetch_all_sources()
            by_url: Dict[str, int] = {u: hint for u, hint in fetched}
            if include_existing:
                with self._lock:
                    existing = [e["url"] for e in self._entries]
                for url in existing:
                    by_url.setdefault(url, 0)
            ordered = sorted(by_url.items(), key=lambda kv: (kv[1], kv[0]))
            candidates = [u for u, _ in ordered[: self._max_candidates]]
            self._stats["fetched"] = len(fetched)
            self._stats["checked"] = len(candidates)
            entries, alive, dead = self._validate_many(candidates)
            with self._lock:
                self._entries = entries
                self._by_url = {e["url"]: e for e in entries}
                self._index = 0
                self._stats["alive"] = alive
                self._stats["dead"] = dead
            self._last_refresh_ok = time.time()
            self._last_health_check = self._last_refresh_ok
            self._last_refresh_error = ""
            self._save_state()
            logger.info(
                "proxy_pool_refreshed fetched=%d checked=%d alive=%d dead=%d kept=%d avg_ms=%d",
                len(fetched), len(candidates), alive, dead, len(entries),
                self._avg_latency_locked(),
            )
            return self.stats()
        except Exception as exc:
            self._last_refresh_error = f"{type(exc).__name__}: {exc}"[:200]
            logger.error("proxy_pool_refresh_failed: %s", self._last_refresh_error)
            return self.stats()
        finally:
            self._refreshing = False
            self._refresh_lock.release()

    def check_existing(self) -> Dict[str, Any]:
        """Re-validate current pool and prune dead proxies."""
        if not self._enabled:
            return self.stats()
        if not self._refresh_lock.acquire(blocking=False):
            return self.stats()
        try:
            with self._lock:
                urls = [e["url"] for e in self._entries]
                old_meta = {e["url"]: dict(e) for e in self._entries}
            if not urls:
                self._last_health_check = time.time()
                return self.stats()
            entries, alive, dead = self._validate_many(urls)
            # Preserve failure counters for proxies that are still alive.
            for entry in entries:
                prev = old_meta.get(entry["url"]) or {}
                entry["fails"] = int(prev.get("fails") or 0)
            with self._lock:
                self._entries = entries
                self._by_url = {e["url"]: e for e in entries}
                if self._index >= len(entries):
                    self._index = 0
                self._stats["alive"] = alive
                self._stats["dead"] = dead
                self._stats["pruned"] += dead
            self._last_health_check = time.time()
            self._save_state()
            logger.info(
                "proxy_pool_health checked=%d alive=%d dead=%d",
                len(urls), alive, dead,
            )
            return self.stats()
        finally:
            self._refresh_lock.release()

    def request_refresh(self) -> None:
        """Trigger an off-thread refresh, throttled to avoid feed hammering."""
        if not self._enabled:
            return
        now = time.time()
        if now - self._last_refresh_attempt < self._refresh_guard_s:
            return
        if self._refreshing:
            return
        threading.Thread(
            target=self.refresh_now, name="proxy-refresh", daemon=True,
        ).start()

    def start(self) -> None:
        """Start the background refresh/health thread (idempotent)."""
        if not self._enabled:
            logger.info("proxy_pool_disabled")
            return
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop_evt.clear()
            self._thread = threading.Thread(
                target=self._loop, name="proxy-pool", daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._started = False
        self._thread = None

    def _loop(self) -> None:
        now = time.time()
        stale = (
            not self._entries
            or not self._last_refresh_ok
            or (now - self._last_refresh_ok) >= self._refresh_s
        )
        if stale:
            try:
                self.refresh_now()
            except Exception as exc:
                logger.warning("proxy_initial_refresh_failed: %s", str(exc)[:120])
        while not self._stop_evt.wait(5.0):
            try:
                now = time.time()
                retry_wait = max(
                    self._refresh_guard_s, min(self._refresh_s, 300.0),
                )
                last_ok_age = (
                    now - self._last_refresh_ok if self._last_refresh_ok else 1e12
                )
                attempt_age = (
                    now - self._last_refresh_attempt
                    if self._last_refresh_attempt else 1e12
                )
                refresh_due = (
                    (last_ok_age >= self._refresh_s or not self._last_refresh_ok)
                    and attempt_age >= retry_wait
                )
                if refresh_due:
                    self.refresh_now()
                    continue
                if (now - self._last_health_check) >= self._check_interval_s:
                    self.check_existing()
                    if len(self) < self._min_pool:
                        self.refresh_now()
                    continue
                if (
                    len(self) < self._min_pool
                    and attempt_age >= self._refresh_guard_s
                ):
                    self.refresh_now()
            except Exception as exc:
                logger.warning("proxy_pool_loop_error: %s", str(exc)[:120])

    # ------------------------------------------------------------------ #
    # Introspection
    # ------------------------------------------------------------------ #
    def _avg_latency_locked(self) -> int:
        with self._lock:
            vals = [int(e.get("latency_ms") or 0) for e in self._entries if e.get("latency_ms")]
            return int(sum(vals) / len(vals)) if vals else 0

    def stats(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            protocols: Dict[str, int] = {}
            countries: Dict[str, int] = {}
            for e in self._entries:
                proto = _proxy_scheme(e["url"]) or "unknown"
                protocols[proto] = protocols.get(proto, 0) + 1
                cc = str(e.get("country") or "??")
                countries[cc] = countries.get(cc, 0) + 1
            count = len(self._entries)
            avg = self._avg_latency_locked()
            stats = dict(self._stats)
            oldest = min(
                (float(e.get("checked_at") or 0) for e in self._entries),
                default=0.0,
            )
        return {
            "enabled": self._enabled,
            "count": count,
            "max_pool": self._max_pool,
            "min_pool": self._min_pool,
            "sources": len(self._sources),
            "refreshing": self._refreshing,
            "last_refresh_at": round(self._last_refresh_ok, 3),
            "last_refresh_age_s": (
                int(now - self._last_refresh_ok) if self._last_refresh_ok else None
            ),
            "last_refresh_attempt_age_s": (
                int(now - self._last_refresh_attempt)
                if self._last_refresh_attempt else None
            ),
            "refresh_interval_s": int(self._refresh_s),
            "health_interval_s": int(self._check_interval_s),
            "oldest_checked_age_s": (
                int(now - oldest) if oldest else None
            ),
            "avg_latency_ms": avg,
            "protocols": protocols,
            "countries": countries,
            "last_error": self._last_refresh_error,
            "stats": stats,
        }


def _main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="Lucid proxy pool admin")
    parser.add_argument("--refresh", action="store_true", help="Run one full refresh")
    parser.add_argument("--check", action="store_true", help="Re-validate current pool")
    parser.add_argument("--stats", action="store_true", help="Print pool stats")
    args = parser.parse_args()
    mgr = ProxyManager()
    if args.refresh:
        mgr.refresh_now()
    elif args.check:
        mgr.check_existing()
    elif args.stats:
        mgr._load_state()
    print(json.dumps(mgr.stats(), indent=2, sort_keys=True))


if __name__ == "__main__":  # pragma: no cover
    _main()
