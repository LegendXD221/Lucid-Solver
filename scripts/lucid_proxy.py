#!/usr/bin/env python3
"""
Lucid Solver Proxy v3 — multi-upstream load balancer with observability,
persistent cache, auth forwarding, and graceful shutdown.

Improvements over v2:
  * Prometheus /metrics endpoint (request latency, status codes, custom gauges
    for per-node breaker state, in-flight, cache size, effective concurrency).
  * Persistent disk cache (diskcache/SQLite) — tokens survive proxy restarts
    within the 280s TTL. No more cold cache after redeploy.
  * API key forwarding — reads X-API-Key from the incoming request and forwards
    it to the upstream solver (which requires it when API_KEY is set in .env).
    Optional PROXY_API_KEY env var protects the proxy itself.
  * Weighted least-connections — UPSTREAMS entries can carry ;w=N to give
    beefier nodes more traffic. Score = (in_flight / weight, ewma_latency, requests).
  * Response-time-aware routing — per-node EWMA of solve latency; faster nodes
    win ties. Adapts to heterogeneous pools.
  * Graceful shutdown — SIGTERM stops accepting new work, waits up to
    GRACEFUL_TIMEOUT for in-flight solves, then exits cleanly.
  * Modern lifespan handler (no deprecated @app.on_event).

ENV (additions over v2)
-----------------------
  UPSTREAMS            comma-sep, optional ;w=N weight per node
                       e.g. http://n1:9001;w=2,http://n2:9002;w=1
  PROXY_API_KEY        if set, proxy requires X-API-Key on every request
  UPSTREAM_API_KEY     if set, proxy forwards this X-API-Key to upstreams
                       (overrides per-request header; use when upstreams
                       share one key)
  CACHE_DIR            disk cache directory (default /tmp/lucid_proxy_cache)
  GRACEFUL_TIMEOUT     s, wait for in-flight on shutdown (default 30)
  METRICS_ENABLED      1/0, expose /metrics (default 1)
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import signal
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Optional

import httpx
from fastapi import FastAPI, Request, Header, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse, Response

# ---------------------------------------------------------------- config
def _parse_upstreams(raw: str) -> list[tuple[str, int]]:
    """Parse 'url;w=N,url2;w=M' into [(url, weight), ...]."""
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part: continue
        url = part; weight = 1
        if ";w=" in part:
            url, w = part.split(";w=", 1)
            try: weight = max(1, int(w))
            except: weight = 1
        out.append((url.strip().rstrip("/"), weight))
    return out or [("http://127.0.0.1:8000", 1)]

UPSTREAMS_RAW     = os.getenv("UPSTREAMS", "http://127.0.0.1:8000")  # solver's default port
UPSTREAMS_PARSED  = _parse_upstreams(UPSTREAMS_RAW)
# Cloud solver API keys — when set, the proxy uses them as fallback upstreams
# for unlimited throughput. Local solver is always tried first (free + fast).
CAPSOLVER_KEY     = os.getenv("CAPSOLVER_KEY", "")    # capsolver.com API key
TWOCAPTCHA_KEY    = os.getenv("TWOCAPTCHA_KEY", "")   # 2captcha.com API key
CLOUD_TIMEOUT     = int(os.getenv("CLOUD_TIMEOUT", "30"))  # max seconds to wait for cloud solve
CLOUD_MAX_CONCURRENCY = int(os.getenv("CLOUD_MAX_CONCURRENCY", "50"))  # parallel cloud solves
PER_NODE_CONCURRENCY = int(os.getenv("PER_NODE_CONCURRENCY", "1"))
MAX_QUEUE         = int(os.getenv("MAX_QUEUE", "32"))
QUEUE_TIMEOUT     = float(os.getenv("QUEUE_TIMEOUT", "30"))
CACHE_TTL         = int(os.getenv("CACHE_TTL", "280"))
FAILURE_THRESHOLD = int(os.getenv("FAILURE_THRESHOLD", "3"))
RECOVERY_INTERVAL = float(os.getenv("RECOVERY_INTERVAL", "8"))
PER_CALL_TIMEOUT  = float(os.getenv("PER_CALL_TIMEOUT", "60"))
MAX_RETRIES       = int(os.getenv("MAX_RETRIES", "2"))
PREWARM_POLL      = float(os.getenv("PREWARM_POLL", "20"))
PORT              = int(os.getenv("PORT", "8787"))
LOG_LEVEL         = os.getenv("LOG_LEVEL", "INFO").upper()
PROXY_API_KEY     = os.getenv("PROXY_API_KEY", "")  # protects the proxy itself
UPSTREAM_API_KEY  = os.getenv("UPSTREAM_API_KEY", "")  # forwarded to upstreams
CACHE_DIR         = os.getenv("CACHE_DIR", "/tmp/lucid_proxy_cache")
CACHE_SIZE_LIMIT  = int(os.getenv("CACHE_SIZE_LIMIT", str(200 * 1024 * 1024)))  # 200MB max
EVICT_INTERVAL    = int(os.getenv("EVICT_INTERVAL", "60"))  # seconds between expired-entry cleanup
DISK_WARN_PCT     = int(os.getenv("DISK_WARN_PCT", "80"))  # warn if disk usage exceeds this %
SELF_PING_INTERVAL = int(os.getenv("SELF_PING_INTERVAL", "10"))  # self-ping every N seconds
REDIS_URL         = os.getenv("REDIS_URL", "")  # shared cache across instances (e.g. redis://localhost:6379)
ASYNC_SOLVE_ENABLED = os.getenv("ASYNC_SOLVE", "1") == "1"  # submit+poll mode for high throughput
# Hot token pool: pre-solve popular sitekeys so requests are served instantly
# Format: sitekey:url,sitekey:url,... (each pair separated by comma)
# Example: HOT_SITEKEYS=0x4AAA...:https://api.efg2g.social/,0x4BBB...:https://other.com/
# Or simple comma-separated sitekeys with a single HOT_TARGET_URL
HOT_SITEKEYS_RAW = os.getenv("HOT_SITEKEYS", "")
HOT_POOL_SIZE    = int(os.getenv("HOT_POOL_SIZE", "10"))  # pre-solved tokens per sitekey
HOT_TARGET_URL   = os.getenv("HOT_TARGET_URL", "")  # default URL if sitekey has no :url
HOT_REFILL_INTERVAL = int(os.getenv("HOT_REFILL_INTERVAL", "5"))

# Parse HOT_SITEKEYS into a list of (sitekey, url) pairs
def _parse_hot_sitekeys(raw):
    """Parse 'sitekey1:url1,sitekey2:url2' into [(sitekey, url), ...]."""
    pairs = []
    for part in raw.split(","):
        part = part.strip()
        if not part: continue
        if ":" in part and not part.startswith("0x"):
            # Format: url:sitekey (legacy)
            pairs.append((part.split(":")[-1], part))
        elif ":" in part and part.startswith("0x"):
            # Format: sitekey:url
            sk, url = part.split(":", 1)
            pairs.append((sk.strip(), url.strip()))
        else:
            # Just a sitekey — use HOT_TARGET_URL
            pairs.append((part, HOT_TARGET_URL))
    return pairs

HOT_SITEKEYS = _parse_hot_sitekeys(HOT_SITEKEYS_RAW)
GRACEFUL_TIMEOUT  = float(os.getenv("GRACEFUL_TIMEOUT", "30"))
METRICS_ENABLED   = os.getenv("METRICS_ENABLED", "1") == "1"
EWMA_ALPHA        = 0.3  # smoothing for response-time EWMA
RATE_LIMIT        = int(os.getenv("RATE_LIMIT", "0"))  # req/min per IP; 0 = disabled
COALESCE_ENABLED  = os.getenv("COALESCE_ENABLED", "1") == "1"  # single-flight identical solves
COALESCE_GRACE_MS = int(os.getenv("COALESCE_GRACE_MS", "500"))  # keep future alive briefly after completion
LOG_JSON          = os.getenv("LOG_JSON", "0") == "1"  # match solver's JSON log format
WIDGET_FALLBACK   = os.getenv("WIDGET_FALLBACK", "1") == "1"  # auto-try other widget types on failure
STALE_WHILE_REVALIDATE = os.getenv("STALE_REVALIDATE", "1") == "1"  # serve stale + refresh in background

# ---------------------------------------------------------------- logging
import uuid as _uuid
if LOG_JSON:
    class _JsonFormatter(logging.Formatter):
        _SYS = ("name","msg","args","levelname","levelno","pathname","filename",
            "module","exc_info","exc_text","stack_info","lineno","funcName",
            "created","msecs","relativeCreated","thread","threadName",
            "processName","process","message","asctime","taskName")
        def format(self, r):
            p = {"ts": round(time.time(),3), "level": r.levelname,
                 "logger": r.name, "msg": r.getMessage()}
            for k,v in r.__dict__.items():
                if k not in self._SYS and not k.startswith("_"):
                    p[k] = v
            if r.exc_info: p["exc"] = self.formatException(r.exc_info)
            return json.dumps(p, ensure_ascii=False, default=str)
    _h = logging.StreamHandler()
    _h.setFormatter(_JsonFormatter())
    logging.basicConfig(level=LOG_LEVEL, handlers=[_h])
else:
    logging.basicConfig(level=LOG_LEVEL,
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s")
log = logging.getLogger("lucid-proxy")

# ---------------------------------------------------------------- disk cache
# size_limit triggers automatic eviction of oldest entries when exceeded.
# This prevents the cache from filling the disk on a 20GB VPS.
try:
    import diskcache
    import shutil as _shutil
    _disk = diskcache.Cache(CACHE_DIR, size_limit=CACHE_SIZE_LIMIT)
    log.info("persistent disk cache at %s (size_limit=%dMB, items=%d)",
             CACHE_DIR, CACHE_SIZE_LIMIT // (1024*1024), len(_disk))
except Exception as e:
    log.warning("diskcache unavailable (%s), falling back to in-memory", e)
    _disk = None

# ---------------------------------------------------------------- redis cache
# Optional shared Redis cache — when REDIS_URL is set, tokens are shared
# across ALL proxy instances. This dramatically increases cache hit rate
# in a distributed deployment (multiple proxy processes / machines).
_redis = None
if REDIS_URL:
    try:
        import redis as _redis_mod
        _redis = _redis_mod.Redis.from_url(REDIS_URL, decode_responses=True)
        _redis.ping()
        log.info("redis shared cache connected: %s", REDIS_URL)
    except Exception as e:
        log.warning("redis unavailable (%s), using local cache only", e)
        _redis = None

def _disk_usage_bytes(path: str = CACHE_DIR) -> int:
    """Get total size of cache directory on disk (including SQLite overhead)."""
    try:
        total = 0
        for dirpath, _, files in os.walk(path):
            for f in files:
                fp = os.path.join(dirpath, f)
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
        return total
    except Exception:
        return 0

def _filesystem_usage(path: str = "/") -> dict:
    """Get filesystem usage for the disk containing `path`."""
    try:
        st = os.statvfs(path)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = total - free
        return {
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": free,
            "used_pct": round(100 * used / total, 1) if total > 0 else 0,
            "total_gb": round(total / (1024**3), 1),
            "used_gb": round(used / (1024**3), 1),
            "free_gb": round(free / (1024**3), 1),
        }
    except Exception:
        return {}

async def _evict_expired_loop():
    """Background task: every EVICT_INTERVAL seconds, delete expired cache
    entries and vacuum the SQLite database to reclaim disk space."""
    assert _disk is not None
    while True:
        await asyncio.sleep(EVICT_INTERVAL)
        try:
            now = time.time()
            expired = 0
            # diskcache supports expired tag via the 'expire' argument on set()
            # but we also store expires_at in the JSON body — check both
            for key in list(_disk.iterkeys()):
                try:
                    raw = _disk.get(key)
                    if raw:
                        entry = json.loads(raw)
                        if entry.get("expires_at", 0) < now:
                            _disk.delete(key)
                            expired += 1
                except Exception:
                    pass
            # also let diskcache do its own size-based eviction
            _disk.expire()  # diskcache built-in: remove entries past their diskcache TTL
            if expired > 0:
                log.info("disk cache: evicted %d expired entries", expired)
            # periodically vacuum to reclaim space from deleted entries
            if expired > 10:
                try:
                    _disk.vacuum()
                    log.info("disk cache: vacuumed SQLite (reclaimed space)")
                except Exception:
                    pass
        except Exception as e:
            log.warning("disk cache eviction error: %r", e)

# ---------------------------------------------------------------- prometheus
_prom = None  # built once during lifespan startup (avoids double-registration)
if METRICS_ENABLED:
    try:
        from prometheus_client import Gauge, Counter, generate_latest, CONTENT_TYPE_LATEST, REGISTRY
    except Exception as e:
        log.warning("prometheus_client unavailable (%s), /metrics disabled", e)
        METRICS_ENABLED = False

def _build_prom_metrics():
    """Build prometheus metrics. Idempotent — reuses existing if already
    registered (handles the __main__ vs lucid_proxy double-import case)."""
    global _prom
    if _prom is not None: return _prom
    metrics = {}
    def _gauge(name, desc, labels=()):
        # check if already registered by a previous import
        for c in REGISTRY.collect():
            if c.name == name and hasattr(c, 'labels'):
                return c
        return Gauge(name, desc, list(labels))
    def _counter(name, desc, labels=()):
        for c in REGISTRY.collect():
            if c.name == name and hasattr(c, 'labels'):
                return c
        return Counter(name, desc, list(labels))
    metrics["breaker_open"]    = _gauge("lucid_breaker_open", "1 if node breaker is open", ["node"])
    metrics["in_flight"]       = _gauge("lucid_in_flight", "In-flight on node", ["node"])
    metrics["node_ok"]         = _counter("lucid_node_ok_total", "Successful solves per node", ["node"])
    metrics["node_fail"]       = _counter("lucid_node_fail_total", "Failed solves per node", ["node"])
    metrics["cache_size"]      = _gauge("lucid_cache_size", "Items in token cache")
    metrics["cache_hits"]      = _counter("lucid_cache_hits_total", "Cache hits")
    metrics["cache_misses"]    = _counter("lucid_cache_misses_total", "Cache misses")
    metrics["shed"]            = _counter("lucid_shed_total", "Requests shed (503)")
    metrics["eff_concurrency"] = _gauge("lucid_effective_concurrency", "N nodes x per_node_concurrency")
    metrics["requests"]        = _counter("lucid_requests_total", "Total /solve requests")
    metrics["coalesced"]       = _counter("lucid_coalesced_total",
        "Concurrent identical requests that shared an in-flight solve")
    metrics["rate_limited"]    = _counter("lucid_rate_limited_total",
        "Requests rejected by rate limiter (429)")
    _prom = metrics
    return _prom

# ---------------------------------------------------------------- state
@dataclass
class CacheEntry:
    token: str
    body: dict
    expires_at: float

@dataclass
class NodeStats:
    requests: int = 0
    ok: int = 0
    fail: int = 0
    s5xx: int = 0
    timeout: int = 0
    retries_received: int = 0
    last_ok: Optional[float] = None
    last_fail: Optional[float] = None
    ewma_latency_ms: float = 0.0  # exponentially weighted moving average

class Breaker:
    CLOSED="closed"; OPEN="open"; HALF_OPEN="half_open"
    def __init__(self) -> None:
        self.state = Breaker.CLOSED
        self.failures = 0
        self.opened_at = 0.0
        self.probe_in_flight = False
        self.cond = asyncio.Condition()
    async def is_open(self) -> bool:
        async with self.cond: return self.state != Breaker.CLOSED
    async def record_success(self) -> None:
        async with self.cond:
            if self.state != Breaker.CLOSED:
                log.warning("node breaker %s -> CLOSED", self.state)
            self.failures = 0; self.state = Breaker.CLOSED
            self.probe_in_flight = False; self.cond.notify_all()
    async def record_failure(self) -> None:
        async with self.cond:
            self.failures += 1
            if self.state == Breaker.HALF_OPEN:
                self.state = Breaker.OPEN; self.opened_at = time.time()
                self.probe_in_flight = False
                log.error("node HALF_OPEN probe failed -> OPEN")
                self.cond.notify_all(); return
            if self.failures >= FAILURE_THRESHOLD and self.state == Breaker.CLOSED:
                self.state = Breaker.OPEN; self.opened_at = time.time()
                log.error("node CLOSED -> OPEN after %d failures", self.failures)
                self.cond.notify_all()
    async def try_acquire_probe(self) -> bool:
        async with self.cond:
            if self.state == Breaker.CLOSED: return True
            if self.state == Breaker.OPEN:
                if self.probe_in_flight: return False
                if time.time() - self.opened_at < RECOVERY_INTERVAL: return False
                self.state = Breaker.HALF_OPEN; self.probe_in_flight = True
                log.warning("node OPEN -> HALF_OPEN (probe)")
                return True
            return False

class Upstream:
    """One solver node in the pool."""
    def __init__(self, url: str, idx: int, weight: int = 1) -> None:
        self.url = url; self.idx = idx; self.weight = weight
        self.breaker = Breaker()
        self.slots = asyncio.Semaphore(PER_NODE_CONCURRENCY)
        self.in_flight = 0
        self.stats = NodeStats()
        self.alive_browser = None
    async def healthy(self) -> bool:
        return not await self.breaker.is_open()
    def mark_busy(self) -> None:
        self.in_flight += 1
    async def wait_slot(self) -> None:
        await self.slots.acquire()
    def release_slot(self) -> None:
        self.slots.release(); self.in_flight -= 1
    def record_latency(self, ms: float) -> None:
        a = EWMA_ALPHA
        self.stats.ewma_latency_ms = (1 - a) * self.stats.ewma_latency_ms + a * ms
    def routing_score(self) -> tuple:
        """Lower = preferred. Normalizes in_flight by weight, then prefers
        faster nodes (lower EWMA latency), then fewer total requests."""
        return (self.in_flight / self.weight, self.stats.ewma_latency_ms,
                self.stats.requests)

class Pool:
    def __init__(self, entries: list[tuple[str, int]]) -> None:
        self.nodes: list[Upstream] = [Upstream(u, i, w) for i, (u, w) in enumerate(entries)]
        self.queue_slots = asyncio.Semaphore(MAX_QUEUE)
        self.pick_lock = asyncio.Lock()
        self._shutting_down = False
    async def pick_and_acquire(self, exclude: set[int] = set()) -> Optional[Upstream]:
        async with self.pick_lock:
            if self._shutting_down: return None
            candidates = []
            for n in self.nodes:
                if n.idx in exclude: continue
                if await n.breaker.is_open():
                    allowed = await n.breaker.try_acquire_probe()
                    if not allowed: continue
                candidates.append(n)
            if not candidates: return None
            candidates.sort(key=lambda n: n.routing_score())
            node = candidates[0]
            node.mark_busy()
        await node.wait_slot()
        return node
    async def all_open(self) -> bool:
        for n in self.nodes:
            if not await n.breaker.is_open(): return False
        return True

# globals
stats_global = {"requests_total": 0, "cache_hits": 0, "cache_misses": 0,
                "shed": 0, "all_nodes_open": 0,
                "coalesced": 0, "rate_limited": 0}
cache: dict[str, CacheEntry] = {}  # in-memory fallback / mirror
pool: Pool | None = None
client: httpx.AsyncClient | None = None

# ---------------------------------------------------------------- coalescing
# Single-flight: if N concurrent requests arrive for the same cache key,
# only ONE goes upstream; the rest await the same future and share the result.
_inflight: dict[str, asyncio.Future] = {}
_inflight_lock = asyncio.Lock()

async def coalesce_or_solve(key: str, solve_fn, body: dict, api_key=None):
    """If a solve for this key is already in-flight, await its result.
    Otherwise, register a new future and run the solve.

    The future stays in _inflight for COALESCE_GRACE_MS after completion
    so concurrent requests that arrive within the grace window still share
    the result instead of firing a duplicate upstream call."""
    if not COALESCE_ENABLED or key is None:
        return await solve_fn(body, api_key=api_key)
    async with _inflight_lock:
        existing = _inflight.get(key)
        if existing is not None and not existing.done():
            stats_global["coalesced"] += 1
            if _prom: _prom["coalesced"].inc()
            log.debug("coalesce: key=%s... shared in-flight solve", key[:12])
            result = await existing
            if isinstance(result, JSONResponse):
                import json as _j
                try:
                    raw = _j.loads(result.body)
                    out = dict(raw)
                    out["_cache"] = "coalesced"
                    # DON'T copy headers — Content-Length must be recomputed
                    # for the new body to avoid LocalProtocolError
                    return JSONResponse(out, status_code=result.status_code)
                except Exception:
                    return result
            return result
        # check for a recently-completed result (grace window)
        if existing is not None and existing.done():
            try:
                result = existing.result()
                stats_global["coalesced"] += 1
                if _prom: _prom["coalesced"].inc()
                if isinstance(result, JSONResponse):
                    import json as _j
                    raw = _j.loads(result.body)
                    out = dict(raw)
                    out["_cache"] = "coalesced"
                    return JSONResponse(out, status_code=result.status_code)
                return result
            except Exception:
                pass  # the old future errored; start fresh
        # no in-flight; create a future and run the solve
        fut = asyncio.get_event_loop().create_future()
        _inflight[key] = fut
    try:
        result = await solve_fn(body, api_key=api_key)
        if not fut.done():
            fut.set_result(result)
        return result
    except Exception as e:
        if not fut.done():
            fut.set_exception(e)
        raise
    finally:
        # keep the future in _inflight for a grace period so concurrent
        # requests that arrive just after completion can still share it
        async def _cleanup():
            await asyncio.sleep(COALESCE_GRACE_MS / 1000.0)
            async with _inflight_lock:
                _inflight.pop(key, None)
        asyncio.create_task(_cleanup())

# ---------------------------------------------------------------- rate limiter
class TokenBucket:
    """Simple per-IP token bucket. RATE_LIMIT tokens per 60s, refill continuously."""
    def __init__(self, rate_per_min: int):
        self.rate = rate_per_min
        self.capacity = rate_per_min
        self.tokens: dict[str, list] = {}  # ip -> [tokens, last_refill_ts]
        self._lock = asyncio.Lock()
    async def allow(self, ip: str) -> bool:
        if self.rate <= 0: return True  # disabled
        async with self._lock:
            now = time.time()
            if ip not in self.tokens:
                self.tokens[ip] = [float(self.capacity), now]
            t, last = self.tokens[ip]
            # refill
            elapsed = now - last
            t = min(self.capacity, t + elapsed * (self.rate / 60.0))
            if t < 1.0:
                self.tokens[ip] = [t, now]
                return False
            t -= 1.0
            self.tokens[ip] = [t, now]
            return True

_bucket = TokenBucket(RATE_LIMIT)

# ---------------------------------------------------------------- cloud solvers
# CapSolver and 2Captcha as fallback upstreams for unlimited throughput.
# The proxy tries local solvers first (free + fast). If all local nodes are
# saturated or breaker-open, it falls back to cloud APIs which have massive
# browser farms and can handle 90+ solves/second.

_cloud_semaphore = asyncio.Semaphore(CLOUD_MAX_CONCURRENCY)
_cloud_stats = {"capsolver_ok": 0, "capsolver_fail": 0,
                "twocaptcha_ok": 0, "twocaptcha_fail": 0}

async def solve_capsolver(body: dict) -> tuple[int, dict]:
    """Solve via CapSolver API. Returns (status, body) like call_node."""
    if not CAPSOLVER_KEY:
        return 0, {"error": "CAPSOLVER_KEY not set", "_kind": "other"}
    async with _cloud_semaphore:
        try:
            # Step 1: create task
            task_req = {
                "clientKey": CAPSOLVER_KEY,
                "task": {
                    "type": "AntiTurnstileTaskProxyLess",
                    "websiteURL": body.get("url", ""),
                    "websiteKey": body.get("sitekey", ""),
                }
            }
            r = await client.post("https://api.capsolver.com/createTask",
                                  json=task_req, timeout=15)
            data = r.json()
            if data.get("errorId"):
                _cloud_stats["capsolver_fail"] += 1
                return 0, {"error": f"capsolver: {data.get('errorDescription','?')}",
                           "_kind": "other"}
            task_id = data.get("taskId")
            if not task_id:
                _cloud_stats["capsolver_fail"] += 1
                return 0, {"error": "capsolver: no taskId", "_kind": "other"}

            # Step 2: poll for result
            deadline = time.time() + CLOUD_TIMEOUT
            while time.time() < deadline:
                await asyncio.sleep(2)
                r = await client.post("https://api.capsolver.com/getTaskResult",
                    json={"clientKey": CAPSOLVER_KEY, "taskId": task_id}, timeout=15)
                d = r.json()
                if d.get("status") == "ready":
                    token = d.get("solution", {}).get("token", "")
                    if token:
                        _cloud_stats["capsolver_ok"] += 1
                        return 200, {"token": token, "elapsed_ms": 0,
                                     "status": "success", "attempts": 1,
                                     "widget_type": body.get("widget_type","managed"),
                                     "proxy_used": None, "error": None}
                if d.get("errorId"):
                    _cloud_stats["capsolver_fail"] += 1
                    return 0, {"error": f"capsolver: {d.get('errorDescription','?')}",
                               "_kind": "other"}
            _cloud_stats["capsolver_fail"] += 1
            return 0, {"error": "capsolver: timeout", "_kind": "timeout"}
        except Exception as e:
            _cloud_stats["capsolver_fail"] += 1
            return 0, {"error": f"capsolver: {e!r}", "_kind": "other"}

async def solve_2captcha(body: dict) -> tuple[int, dict]:
    """Solve via 2Captcha API. Returns (status, body) like call_node."""
    if not TWOCAPTCHA_KEY:
        return 0, {"error": "TWOCAPTCHA_KEY not set", "_kind": "other"}
    async with _cloud_semaphore:
        try:
            # Step 1: submit
            r = await client.post("https://api.2captcha.com/createTask", json={
                "clientKey": TWOCAPTCHA_KEY,
                "task": {
                    "type": "TurnstileTaskProxyless",
                    "websiteURL": body.get("url", ""),
                    "websiteKey": body.get("sitekey", ""),
                }
            }, timeout=15)
            data = r.json()
            if data.get("errorId"):
                _cloud_stats["twocaptcha_fail"] += 1
                return 0, {"error": f"2captcha: {data.get('errorDescription','?')}",
                           "_kind": "other"}
            task_id = data.get("taskId")
            if not task_id:
                _cloud_stats["twocaptcha_fail"] += 1
                return 0, {"error": "2captcha: no taskId", "_kind": "other"}

            # Step 2: poll
            deadline = time.time() + CLOUD_TIMEOUT
            while time.time() < deadline:
                await asyncio.sleep(3)
                r = await client.post("https://api.2captcha.com/getTaskResult",
                    json={"clientKey": TWOCAPTCHA_KEY, "taskId": task_id}, timeout=15)
                d = r.json()
                if d.get("status") == "ready":
                    token = d.get("solution", {}).get("token", "")
                    if token:
                        _cloud_stats["twocaptcha_ok"] += 1
                        return 200, {"token": token, "elapsed_ms": 0,
                                     "status": "success", "attempts": 1,
                                     "widget_type": body.get("widget_type","managed"),
                                     "proxy_used": None, "error": None}
                if d.get("errorId"):
                    _cloud_stats["twocaptcha_fail"] += 1
                    return 0, {"error": f"2captcha: {d.get('errorDescription','?')}",
                               "_kind": "other"}
            _cloud_stats["twocaptcha_fail"] += 1
            return 0, {"error": "2captcha: timeout", "_kind": "timeout"}
        except Exception as e:
            _cloud_stats["twocaptcha_fail"] += 1
            return 0, {"error": f"2captcha: {e!r}", "_kind": "other"}

async def solve_via_cloud(body: dict) -> tuple[int, dict]:
    """Try cloud solvers in order: CapSolver first (faster), then 2Captcha."""
    if CAPSOLVER_KEY:
        s, d = await solve_capsolver(body)
        if s == 200: return s, d
    if TWOCAPTCHA_KEY:
        s, d = await solve_2captcha(body)
        if s == 200: return s, d
    return 0, {"error": "all cloud solvers failed", "_kind": "other"}

def has_cloud_fallback() -> bool:
    return bool(CAPSOLVER_KEY or TWOCAPTCHA_KEY)

# ---------------------------------------------------------------- helpers
def cache_key(body: dict) -> str:
    fields = ("url","sitekey","widget_type","action","cdata",
              "theme","size","language","appearance","execution")
    raw = "|".join(f"{f}={body.get(f) or ''}" for f in fields)
    return hashlib.sha256(raw.encode()).hexdigest()

def cache_get(key: str) -> Optional[CacheEntry]:
    # 1. try Redis first (shared across all proxy instances — highest hit rate)
    if _redis is not None:
        try:
            raw = _redis.get(f"tc:{key}")
            if raw:
                entry = json.loads(raw)
                if entry["expires_at"] > time.time():
                    return CacheEntry(entry["token"], entry["body"], entry["expires_at"])
        except Exception:
            pass
    # 2. try disk (survives restarts)
    if _disk is not None:
        try:
            raw = _disk.get(key)
            if raw:
                entry = json.loads(raw)
                if entry["expires_at"] > time.time():
                    return CacheEntry(entry["token"], entry["body"], entry["expires_at"])
                else:
                    _disk.delete(key)
        except Exception:
            pass
    # 3. fallback to in-memory
    e = cache.get(key)
    if not e: return None
    if e.expires_at < time.time():
        cache.pop(key, None); return None
    return e

def cache_put(key: str, token: str, body: dict) -> None:
    entry = {"token": token, "body": body, "expires_at": time.time() + CACHE_TTL}
    raw = json.dumps(entry)
    cache[key] = CacheEntry(token, body, entry["expires_at"])  # mirror in memory
    if _redis is not None:
        try: _redis.setex(f"tc:{key}", CACHE_TTL, raw)
        except Exception: pass
    if _disk is not None:
        try: _disk.set(key, raw, expire=CACHE_TTL)
        except Exception: pass

def cache_clear_all() -> int:
    n = len(cache) + (len(_disk) if _disk else 0)
    cache.clear()
    if _disk is not None:
        try: _disk.clear()
        except Exception: pass
    return n

async def call_node(node: Upstream, body: dict,
                    api_key: Optional[str] = None) -> tuple[int, dict]:
    assert client is not None
    headers = {}
    key = api_key or UPSTREAM_API_KEY
    if key:
        headers["X-API-Key"] = key
    t0 = time.perf_counter()
    try:
        r = await client.post(f"{node.url}/solve", json=body, headers=headers,
                              timeout=PER_CALL_TIMEOUT)
        dt_ms = (time.perf_counter() - t0) * 1000
        node.record_latency(dt_ms)
        try: data = r.json()
        except Exception: data = {"error": f"non-json, http {r.status_code}"}
        return r.status_code, data
    except httpx.TimeoutException:
        # actual elapsed, not the full timeout — avoids inflating EWMA
        dt_ms = (time.perf_counter() - t0) * 1000
        node.record_latency(dt_ms)
        return 0, {"error": "timeout", "_kind": "timeout"}
    except httpx.HTTPError as e:
        # connection refused, DNS failure, etc — record ACTUAL elapsed time
        # (near-instant for connection refused), not the full timeout
        dt_ms = (time.perf_counter() - t0) * 1000
        node.record_latency(dt_ms)
        return 0, {"error": f"http: {e!r}", "_kind": "http"}
    except Exception as e:
        dt_ms = (time.perf_counter() - t0) * 1000
        if dt_ms > 0: node.record_latency(dt_ms)
        return 0, {"error": f"{e!r}", "_kind": "other"}

async def node_health(node: Upstream) -> dict | None:
    assert client is not None
    try:
        headers = {}
        if UPSTREAM_API_KEY: headers["X-API-Key"] = UPSTREAM_API_KEY
        r = await client.get(f"{node.url}/health", headers=headers, timeout=10)
        return r.json() if r.status_code == 200 else {"_http": r.status_code}
    except Exception as e:
        return {"_error": str(e)[:120]}

async def prewarm_node(node: Upstream) -> bool:
    assert client is not None
    try:
        headers = {}
        if UPSTREAM_API_KEY: headers["X-API-Key"] = UPSTREAM_API_KEY
        r = await client.post(f"{node.url}/prewarm", headers=headers, timeout=15)
        return r.status_code == 200
    except Exception:
        return False

def _update_prom_gauges() -> None:
    if not _prom or pool is None: return
    for n in pool.nodes:
        _prom["breaker_open"].labels(node=f"node{n.idx}").set(
            1 if n.breaker.state != Breaker.CLOSED else 0)
        _prom["in_flight"].labels(node=f"node{n.idx}").set(n.in_flight)
    _prom["cache_size"].set(len(cache))
    _prom["eff_concurrency"].set(len(pool.nodes) * PER_NODE_CONCURRENCY)

# ---------------------------------------------------------------- solve flow
# Widget types to try in fallback order (managed is most common)
_WIDGET_FALLBACK_ORDER = ["managed", "non-interactive", "invisible"]

def _cache_get_stale(key: str) -> Optional[CacheEntry]:
    """Like cache_get but returns entries even if expired (for stale-while-revalidate)."""
    # disk
    if _disk is not None:
        try:
            raw = _disk.get(key)
            if raw:
                entry = json.loads(raw)
                return CacheEntry(entry["token"], entry["body"], entry["expires_at"])
        except Exception:
            pass
    return cache.get(key)

async def _background_refresh(key: str, body: dict, api_key=None):
    """Refresh a stale cache entry in the background (fire-and-forget)."""
    try:
        log.info("background_refresh: key=%s...", key[:12])
        # do a fresh solve (bypassing cache) and update it
        result = await _do_solve_internal(body, api_key=api_key, skip_cache=True)
        if isinstance(result, JSONResponse) and result.status_code == 200:
            log.info("background_refresh: key=%s... refreshed", key[:12])
    except Exception as e:
        log.warning("background_refresh failed: %r", e)

async def do_solve(body: dict, api_key: Optional[str] = None) -> JSONResponse:
    stats_global["requests_total"] += 1
    if _prom: _prom["requests"].inc()

    # 0. hot token pool — serve INSTANTLY if this sitekey is pre-solved
    sk = body.get("sitekey", "")
    # HOT_SITEKEYS is now a list of (sitekey, url) pairs
    _hot_sk_set = {s for s, _ in HOT_SITEKEYS}
    if _hot_sk_set and sk in _hot_sk_set:
        pooled = hot_pool_get(sk)
        if pooled:
            _update_prom_gauges()
            return JSONResponse(pooled)

    # 1. shared cache (with stale-while-revalidate)
    use_cache = not body.get("proxy")
    key = cache_key(body) if use_cache else None
    if key:
        cached = cache_get(key)  # fresh (not expired)
        if cached:
            stats_global["cache_hits"] += 1
            if _prom: _prom["cache_hits"].inc()
            out = dict(cached.body); out["_cache"] = "hit"
            _update_prom_gauges()
            return JSONResponse(out)
        # stale-while-revalidate: serve stale entry + refresh in background
        if STALE_WHILE_REVALIDATE:
            stale = _cache_get_stale(key)
            if stale and stale.expires_at > time.time() - CACHE_TTL * 2:
                # serve stale but kick off a background refresh
                stats_global["cache_hits"] += 1
                if _prom: _prom["cache_hits"].inc()
                out = dict(stale.body); out["_cache"] = "stale"
                asyncio.create_task(_background_refresh(key, body, api_key))
                _update_prom_gauges()
                return JSONResponse(out)
    stats_global["cache_misses"] += 1
    if _prom: _prom["cache_misses"].inc()

    return await _do_solve_internal(body, api_key=api_key, key=key)

async def _do_solve_internal(body: dict, api_key: Optional[str] = None,
                             key: Optional[str] = None,
                             skip_cache: bool = False) -> JSONResponse:
    """Core solve logic with widget_type fallback + retry across nodes."""

    # determine widget types to try
    requested_wt = body.get("widget_type", "managed")
    if WIDGET_FALLBACK and requested_wt == "managed":
        widget_types_to_try = _WIDGET_FALLBACK_ORDER
    else:
        widget_types_to_try = [requested_wt]

    last_error = None
    for wt in widget_types_to_try:
        body_try = dict(body)
        body_try["widget_type"] = wt
        result = await _do_solve_one_widget(body_try, api_key=api_key, key=key,
                                            skip_cache=skip_cache)
        if isinstance(result, JSONResponse) and result.status_code == 200:
            return result
        # if it was a 503 (all nodes unhealthy) or 502 (retries exhausted),
        # try the next widget type
        if isinstance(result, JSONResponse) and result.status_code in (503, 502):
            last_error = result
            continue
        # for other errors (400, 429), return immediately
        return result

    # CLOUD FALLBACK: if all local widget types failed and cloud keys are set,
    # try CapSolver/2Captcha — they have unlimited browser farm capacity
    if has_cloud_fallback() and last_error is not None:
        log.info("cloud fallback: local solvers exhausted, trying cloud API")
        status, data = await solve_via_cloud(body)
        if status == 200 and data.get("status") == "success":
            if not body.get("proxy") and not skip_cache:
                actual_key = cache_key(body)
                cache_put(actual_key, data.get("token",""), data)
            out = dict(data)
            out["_cache"] = "miss"
            out["_node"] = "cloud"
            out["_attempts"] = 1
            _update_prom_gauges()
            return JSONResponse(out)

    return last_error or JSONResponse({"error": "all widget types failed"},
                                      status_code=502)

async def _do_solve_one_widget(body: dict, api_key=None, key=None,
                               skip_cache=False) -> JSONResponse:

    # 2. admission control
    try:
        await asyncio.wait_for(pool.queue_slots.acquire(), timeout=QUEUE_TIMEOUT)
    except asyncio.TimeoutError:
        stats_global["shed"] += 1
        if _prom: _prom["shed"].inc()
        return JSONResponse({"error": "queue full", "retry_after": 2},
                            status_code=503, headers={"Retry-After": "2"})
    try:
        tried: set[int] = set()
        last_status, last_body, last_node_url = 0, {}, None
        for attempt in range(MAX_RETRIES + 1):
            if await pool.all_open():
                stats_global["all_nodes_open"] += 1
                return JSONResponse(
                    {"error": "all upstream nodes unhealthy",
                     "retry_after": int(RECOVERY_INTERVAL)},
                    status_code=503,
                    headers={"Retry-After": str(int(RECOVERY_INTERVAL))})

            node = await pool.pick_and_acquire(exclude=tried)
            if node is None:
                node = await pool.pick_and_acquire(exclude=set())
                if node is None:
                    return JSONResponse(
                        {"error": "no healthy upstream available",
                         "retry_after": int(RECOVERY_INTERVAL)},
                        status_code=503,
                        headers={"Retry-After": str(int(RECOVERY_INTERVAL))})

            try:
                node.stats.requests += 1
                if attempt > 0: node.stats.retries_received += 1
                status, data = await call_node(node, body, api_key=api_key)
                last_status, last_body, last_node_url = status, data, node.url
                kind = data.get("_kind")
                if kind == "timeout":
                    node.stats.timeout += 1; node.stats.fail += 1
                    node.stats.last_fail = time.time()
                    await node.breaker.record_failure()
                    if _prom: _prom["node_fail"].labels(node=f"node{node.idx}").inc()
                    tried.add(node.idx); continue
                if status == 0:
                    node.stats.fail += 1; node.stats.last_fail = time.time()
                    await node.breaker.record_failure()
                    if _prom: _prom["node_fail"].labels(node=f"node{node.idx}").inc()
                    tried.add(node.idx); continue
                if status >= 500:
                    node.stats.s5xx += 1; node.stats.fail += 1
                    node.stats.last_fail = time.time()
                    await node.breaker.record_failure()
                    if _prom: _prom["node_fail"].labels(node=f"node{node.idx}").inc()
                    tried.add(node.idx); continue
                if status == 200 and data.get("status") == "success":
                    node.stats.ok += 1; node.stats.last_ok = time.time()
                    await node.breaker.record_success()
                    if _prom: _prom["node_ok"].labels(node=f"node{node.idx}").inc()
                    # cache under the key matching THIS body_try (which may
                    # have a different widget_type than the original request
                    # if fallback was used)
                    if not body.get("proxy") and not skip_cache:
                        actual_key = cache_key(body)
                        cache_put(actual_key, data.get("token",""), data)
                    out = dict(data)
                    out["_cache"] = "miss"; out["_attempts"] = attempt + 1
                    out["_node"] = f"node{node.idx}"
                    _update_prom_gauges()
                    return JSONResponse(out)
                node.stats.fail += 1; node.stats.last_fail = time.time()
                await node.breaker.record_failure()
                if _prom: _prom["node_fail"].labels(node=f"node{node.idx}").inc()
                tried.add(node.idx); continue
            finally:
                node.release_slot()

        return JSONResponse(
            {"error": "all retries exhausted",
             "last_status": last_status, "last_body": last_body,
             "last_node": last_node_url,
             "retry_after": int(RECOVERY_INTERVAL)},
            status_code=502,
            headers={"Retry-After": str(int(RECOVERY_INTERVAL))})
    finally:
        pool.queue_slots.release()
        _update_prom_gauges()

# ---------------------------------------------------------------- background loops
# Self-ping state: the proxy pings itself AND the upstream periodically
_self_ping = {
    "self":      {"last_ts": 0, "latency_ms": 0, "ok": False, "error": None},
    "upstream":  {"last_ts": 0, "latency_ms": 0, "ok": False, "browser_alive": None, "error": None},
}

async def self_ping_loop():
    """Background loop: every SELF_PING_INTERVAL seconds, ping:
    1. The proxy itself (http://127.0.0.1:PORT/health) — verifies the HTTP server is accepting connections
    2. The upstream solver (first node /health) — verifies the solver is alive
    Results are stored in _self_ping and exposed via /health."""
    assert client is not None
    await asyncio.sleep(3)  # let startup settle
    while True:
        # 1. Self-ping (proxy pinging its own /health endpoint)
        try:
            t0 = time.perf_counter()
            r = await client.get(f"http://127.0.0.1:{PORT}/health", timeout=5)
            dt = (time.perf_counter() - t0) * 1000
            _self_ping["self"] = {"last_ts": time.time(), "latency_ms": round(dt),
                                  "ok": r.status_code == 200, "error": None}
        except Exception as e:
            _self_ping["self"] = {"last_ts": time.time(), "latency_ms": 0,
                                  "ok": False, "error": str(e)[:80]}

        # 2. Upstream ping (ping the first healthy node's /health)
        if pool and pool.nodes:
            node = pool.nodes[0]
            try:
                t0 = time.perf_counter()
                h = await node_health(node)
                dt = (time.perf_counter() - t0) * 1000
                if h and h.get("status") == "ok":
                    _self_ping["upstream"] = {
                        "last_ts": time.time(), "latency_ms": round(dt),
                        "ok": True, "browser_alive": h.get("browser_alive"),
                        "error": None,
                    }
                elif h:
                    # has a response but not status:ok
                    err = h.get("_error") or f"http {h.get('_http', '?')}"
                    _self_ping["upstream"] = {
                        "last_ts": time.time(), "latency_ms": round(dt),
                        "ok": False, "browser_alive": h.get("browser_alive"),
                        "error": err,
                    }
                else:
                    _self_ping["upstream"] = {
                        "last_ts": time.time(), "latency_ms": round(dt),
                        "ok": False, "browser_alive": None,
                        "error": "no response",
                    }
            except Exception as e:
                _self_ping["upstream"] = {"last_ts": time.time(), "latency_ms": 0,
                                          "ok": False, "browser_alive": None,
                                          "error": str(e)[:80]}

        # log status changes
        if not _self_ping["self"]["ok"]:
            log.warning("self-ping FAILED: %s", _self_ping["self"].get("error"))
        if not _self_ping["upstream"]["ok"]:
            log.warning("upstream-ping FAILED: %s", _self_ping["upstream"].get("error"))

        await asyncio.sleep(SELF_PING_INTERVAL)

# ---------------------------------------------------------------- hot token pool
# Pre-solves popular sitekeys so requests are served INSTANTLY from the pool
# without waiting for a browser. This is the key to 90+ solves/second on
# modest hardware: the pool refills in the background at whatever rate the
# browser pool supports, while serving happens at HTTP speed.
#
# Configure via env:
#   HOT_SITEKEYS=0x4AAA...,0x4BBB...   (comma-separated sitekeys to pre-solve)
#   HOT_TARGET_URL=https://example.com (URL registered with those sitekeys)
#   HOT_POOL_SIZE=10                    (tokens to keep ready per sitekey)
#
# When a request arrives for a hot sitekey, the proxy serves from the pool
# immediately (0ms browser wait). The pool refills continuously.

_hot_pool: dict[str, list] = {}  # sitekey -> [{token, body, expires_at}, ...]
_hot_stats = {"served_from_pool": 0, "pre_solved": 0, "refill_cycles": 0}

async def _hot_pool_refill_loop():
    """Background loop: continuously pre-solve hot sitekeys to keep the pool full.
    Supports multiple sitekeys with different URLs."""
    assert client is not None
    if not HOT_SITEKEYS:
        return
    log.warning("hot token pool: pre-solving %d sitekeys (pool_size=%d each)",
                len(HOT_SITEKEYS), HOT_POOL_SIZE)
    await asyncio.sleep(5)  # let solver start
    while True:
        try:
            for sk, target_url in HOT_SITEKEYS:
                if not target_url:
                    log.warning("hot pool: no URL for sitekey %s, skipping", sk[:14])
                    continue
                # count fresh tokens (not expired)
                now = time.time()
                fresh = [t for t in _hot_pool.get(sk, []) if t["expires_at"] > now + 10]
                needed = HOT_POOL_SIZE - len(fresh)
                if needed <= 0:
                    continue
                # pre-solve one token (don't overwhelm the pool all at once)
                body = {
                    "url": target_url,
                    "sitekey": sk,
                    "widget_type": "managed",
                    "cdata": f"hotpool-{int(now)}",
                }
                # use the real solve path (goes through cache, coalescing, etc.)
                result = await do_solve(body)
                if isinstance(result, JSONResponse) and result.status_code == 200:
                    import json as _j
                    try:
                        data = _j.loads(result.body)
                        token = data.get("token", "")
                        if token and token != "XXXX.DUMMY.TOKEN.XXXX":
                            entry = {"token": token, "body": data,
                                     "expires_at": now + CACHE_TTL}
                            _hot_pool.setdefault(sk, []).append(entry)
                            _hot_stats["pre_solved"] += 1
                            log.info("hot pool: pre-solved %s (pool=%d/%d)",
                                     sk[:14], len(_hot_pool[sk]), HOT_POOL_SIZE)
                    except Exception:
                        pass
            _hot_stats["refill_cycles"] += 1
            # clean expired tokens
            now = time.time()
            for sk in _hot_pool:
                _hot_pool[sk] = [t for t in _hot_pool[sk] if t["expires_at"] > now]
        except Exception as e:
            log.warning("hot pool refill error: %r", e)
        await asyncio.sleep(HOT_REFILL_INTERVAL)

def hot_pool_get(sitekey: str):
    """Serve a token from the hot pool if available. Returns the token body or None."""
    pool_list = _hot_pool.get(sitekey)
    if not pool_list:
        return None
    now = time.time()
    # find a fresh token
    for i, entry in enumerate(pool_list):
        if entry["expires_at"] > now + 5:
            # serve it and remove from pool (each token used once)
            _hot_pool[sitekey] = pool_list[:i] + pool_list[i+1:]
            _hot_stats["served_from_pool"] += 1
            out = dict(entry["body"])
            out["_cache"] = "hot_pool"
            out["_pool_remaining"] = len(_hot_pool[sitekey])
            return out
    return None

async def per_node_health_loop(node: Upstream) -> None:
    assert client is not None
    await asyncio.sleep(2)
    while True:
        try:
            h = await node_health(node)
            if h:
                ba = h.get("browser_alive")
                if ba is not None: node.alive_browser = ba
                if ba is False:
                    log.warning("node%d browser_alive=false -> prewarm", node.idx)
                    await prewarm_node(node)
        except Exception as e:
            log.warning("node%d health poll error: %r", node.idx, e)
        await asyncio.sleep(PREWARM_POLL)

async def per_node_recovery_loop(node: Upstream) -> None:
    while True:
        await asyncio.sleep(RECOVERY_INTERVAL)
        if await node.healthy(): continue
        log.warning("node%d breaker %s -> poll + prewarm", node.idx, node.breaker.state)
        h = await node_health(node)
        if h and h.get("browser_alive") is True:
            await prewarm_node(node)
        elif h and h.get("browser_alive") is False:
            await prewarm_node(node)

# ---------------------------------------------------------------- lifespan
@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool, client, _prom
    if METRICS_ENABLED and _prom is None:
        _prom = _build_prom_metrics()
        if _prom: log.info("prometheus /metrics enabled")
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(90.0, connect=10.0),
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50,
                           keepalive_expiry=30.0),
    )
    pool = Pool(UPSTREAMS_PARSED)
    log.warning("proxy v3 up: %d nodes, per_node_concurrency=%d, max_queue=%d, "
                "cache_ttl=%d, effective_concurrency=%d, disk_cache=%s, "
                "metrics=%s, auth=%s, coalesce=%s, rate_limit=%s/min",
                len(pool.nodes), PER_NODE_CONCURRENCY, MAX_QUEUE, CACHE_TTL,
                len(pool.nodes) * PER_NODE_CONCURRENCY,
                "on" if _disk else "off",
                "on" if _prom else "off",
                "proxy+upstream" if (PROXY_API_KEY and UPSTREAM_API_KEY)
                    else "upstream" if UPSTREAM_API_KEY
                    else "proxy" if PROXY_API_KEY else "off",
                "on" if COALESCE_ENABLED else "off",
                RATE_LIMIT if RATE_LIMIT > 0 else "off")
    for n in pool.nodes:
        asyncio.create_task(per_node_health_loop(n))
        asyncio.create_task(per_node_recovery_loop(n))
        ok = await prewarm_node(n)
        log.info("node%d prewarm (%s, w=%d): %s", n.idx, n.url, n.weight,
                 "ok" if ok else "failed")
    # start disk cache eviction loop (prevents disk from filling)
    if _disk is not None:
        asyncio.create_task(_evict_expired_loop())
        log.info("disk cache eviction loop started (interval=%ds)", EVICT_INTERVAL)
    # start self-ping loop (proxy pings itself + upstream periodically)
    asyncio.create_task(self_ping_loop())
    log.info("self-ping loop started (interval=%ds)", SELF_PING_INTERVAL)
    # start hot token pool refill loop
    if HOT_SITEKEYS:
        asyncio.create_task(_hot_pool_refill_loop())
    if _prom: _prom["eff_concurrency"].set(len(pool.nodes) * PER_NODE_CONCURRENCY)
    yield
    # --- graceful shutdown ---
    log.warning("shutdown: marking pool as shutting down, draining in-flight")
    pool._shutting_down = True
    # open all breakers so no new work is accepted
    for n in pool.nodes:
        async with n.breaker.cond:
            n.breaker.state = Breaker.OPEN
            n.breaker.opened_at = time.time()
            n.breaker.cond.notify_all()
    # wait for in-flight to drain (up to GRACEFUL_TIMEOUT)
    deadline = time.time() + GRACEFUL_TIMEOUT
    while time.time() < deadline:
        in_flight = sum(n.in_flight for n in pool.nodes)
        if in_flight == 0:
            log.info("shutdown: all in-flight drained")
            break
        log.info("shutdown: %d in-flight remaining, waiting...", in_flight)
        await asyncio.sleep(1.0)
    if client: await client.aclose()
    if _disk: _disk.close()
    log.warning("shutdown complete")

app = FastAPI(title="Lucid Solver Proxy v3", version="3.0.0", lifespan=lifespan)

# prometheus /metrics endpoint — registered at module level but reads _prom
# which is built during lifespan startup. If _prom is None, returns 503.
@app.get("/metrics")
async def p_metrics() -> Response:
    if _prom is None:
        return JSONResponse({"error": "metrics disabled"}, status_code=503)
    _update_prom_gauges()
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

# ---------------------------------------------------------------- auth dep
async def check_proxy_auth(request: Request) -> Optional[str]:
    """Returns the X-API-Key from the request if proxy auth passes.
    Raises HTTPException if PROXY_API_KEY is set and the key doesn't match."""
    req_key = request.headers.get("X-API-Key")
    if PROXY_API_KEY:
        if req_key != PROXY_API_KEY:
            raise HTTPException(status_code=401, detail="invalid or missing X-API-Key")
    return req_key  # may be None — forwarded to upstream only if UPSTREAM_API_KEY fallback

# ---------------------------------------------------------------- endpoints
@app.post("/solve")
async def p_solve(request: Request) -> JSONResponse:
    # generate request ID for tracing
    req_id = request.headers.get("X-Request-ID") or _uuid.uuid4().hex[:12]
    client_ip = request.client.host if request.client else "unknown"

    try: body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json", "request_id": req_id},
                            status_code=400, headers={"X-Request-ID": req_id})
    for f in ("url","sitekey"):
        if not body.get(f):
            return JSONResponse({"error": f"missing field: {f}", "request_id": req_id},
                                status_code=400, headers={"X-Request-ID": req_id})
    body.setdefault("widget_type", "managed")

    # auth check
    api_key = await check_proxy_auth(request)

    # rate limiting
    if not await _bucket.allow(client_ip):
        stats_global["rate_limited"] += 1
        if _prom: _prom["rate_limited"].inc()
        log.warning("rate_limited ip=%s req_id=%s", client_ip, req_id)
        return JSONResponse(
            {"error": "rate limit exceeded", "retry_after": 60, "request_id": req_id},
            status_code=429, headers={"Retry-After": "60", "X-Request-ID": req_id})

    # coalescing: if the same challenge is already being solved, share the result
    use_cache = not body.get("proxy")
    ckey = cache_key(body) if use_cache else None
    log.info("solve req_id=%s ip=%s sitekey=%s cdata=%s",
             req_id, client_ip, body.get("sitekey","")[:14], body.get("cdata","-"))

    result = await coalesce_or_solve(ckey, do_solve, body, api_key=api_key)
    # attach request ID to response
    if isinstance(result, JSONResponse):
        result.headers["X-Request-ID"] = req_id
    return result

@app.get("/health")
async def p_health() -> JSONResponse:
    nodes = []
    for n in pool.nodes:
        nodes.append({
            "idx": n.idx, "url": n.url, "weight": n.weight,
            "breaker": n.breaker.state, "failures": n.breaker.failures,
            "in_flight": n.in_flight, "browser_alive": n.alive_browser,
            "ok": n.stats.ok, "fail": n.stats.fail,
            "ewma_latency_ms": round(n.stats.ewma_latency_ms, 0),
        })
    # overall status reflects self-ping results
    self_ok = _self_ping["self"]["ok"]
    upstream_ok = _self_ping["upstream"]["ok"]
    if self_ok and upstream_ok:
        overall = "ok"
    elif self_ok and not upstream_ok:
        overall = "degraded"  # proxy is up but upstream is down
    else:
        overall = "down"

    return JSONResponse({
        "proxy": {
            "status": overall,
            "version": "3.0.0",
            "nodes": len(pool.nodes),
            "effective_concurrency": len(pool.nodes) * PER_NODE_CONCURRENCY,
            "queue_free": pool.queue_slots._value if hasattr(pool.queue_slots,"_value") else None,
            "cache_size": len(cache) + (len(_disk) if _disk else 0),
            "disk_cache": _disk is not None,
            "metrics": _prom is not None,
            "shutting_down": pool._shutting_down,
        },
        "self_ping": {
            "interval_s": SELF_PING_INTERVAL,
            "self": {
                "ok": _self_ping["self"]["ok"],
                "latency_ms": _self_ping["self"]["latency_ms"],
                "last_ts": round(_self_ping["self"]["last_ts"], 1) if _self_ping["self"]["last_ts"] else None,
                "error": _self_ping["self"]["error"],
            },
            "upstream": {
                "ok": _self_ping["upstream"]["ok"],
                "latency_ms": _self_ping["upstream"]["latency_ms"],
                "browser_alive": _self_ping["upstream"]["browser_alive"],
                "last_ts": round(_self_ping["upstream"]["last_ts"], 1) if _self_ping["upstream"]["last_ts"] else None,
                "error": _self_ping["upstream"]["error"],
            },
        },
        "disk": {
            **_filesystem_usage("/"),
            "cache_dir": CACHE_DIR,
            "cache_bytes": _disk_usage_bytes(),
            "cache_mb": round(_disk_usage_bytes() / (1024*1024), 1),
            "cache_limit_mb": CACHE_SIZE_LIMIT // (1024*1024),
            "cache_evict_interval_s": EVICT_INTERVAL,
            "disk_warn_pct": DISK_WARN_PCT,
        },
        "hot_pool": {
            "enabled": bool(HOT_SITEKEYS),
            "sitekeys": [{"sitekey": sk, "url": url} for sk, url in HOT_SITEKEYS],
            "pool_size_target": HOT_POOL_SIZE,
            "served_from_pool": _hot_stats["served_from_pool"],
            "pre_solved": _hot_stats["pre_solved"],
            "current": {sk: len(_hot_pool.get(sk, [])) for sk, _ in HOT_SITEKEYS},
        },
        "nodes": nodes,
    })

@app.get("/stats")
async def p_stats() -> JSONResponse:
    nodes = []
    for n in pool.nodes:
        s = n.stats
        nodes.append({
            "idx": n.idx, "url": n.url, "weight": n.weight,
            "breaker": n.breaker.state, "failures": n.breaker.failures,
            "in_flight": n.in_flight, "alive_browser": n.alive_browser,
            "requests": s.requests, "ok": s.ok, "fail": s.fail,
            "s5xx": s.s5xx, "timeout": s.timeout,
            "retries_received": s.retries_received,
            "ewma_latency_ms": round(s.ewma_latency_ms, 0),
            "last_ok": s.last_ok, "last_fail": s.last_fail,
        })
    total_ok = sum(n.stats.ok for n in pool.nodes)
    total_fail = sum(n.stats.fail for n in pool.nodes)
    cache_total = len(cache) + (len(_disk) if _disk else 0)
    return JSONResponse({
        "global": stats_global,
        "cache": {"size": cache_total, "disk": _disk is not None,
                  "hits": stats_global["cache_hits"],
                  "misses": stats_global["cache_misses"],
                  "hit_rate_pct": round(100 * stats_global["cache_hits"] /
                      max(1, stats_global["cache_hits"] + stats_global["cache_misses"]), 1)},
        "coalescing": {"enabled": COALESCE_ENABLED,
                       "coalesced": stats_global.get("coalesced", 0),
                       "in_flight_now": len(_inflight)},
        "rate_limiting": {"rate_per_min": RATE_LIMIT,
                          "rejected": stats_global.get("rate_limited", 0)},
        "cloud": {
            "enabled": has_cloud_fallback(),
            "capsolver": {"key_set": bool(CAPSOLVER_KEY),
                          "ok": _cloud_stats["capsolver_ok"],
                          "fail": _cloud_stats["capsolver_fail"]},
            "twocaptcha": {"key_set": bool(TWOCAPTCHA_KEY),
                           "ok": _cloud_stats["twocaptcha_ok"],
                           "fail": _cloud_stats["twocaptcha_fail"]},
            "max_concurrency": CLOUD_MAX_CONCURRENCY,
        },
        "nodes": nodes,
        "aggregate_upstream": {"ok": total_ok, "fail": total_fail},
        "config": {"nodes": len(pool.nodes),
                   "per_node_concurrency": PER_NODE_CONCURRENCY,
                   "effective_concurrency": len(pool.nodes) * PER_NODE_CONCURRENCY,
                   "max_queue": MAX_QUEUE, "cache_ttl": CACHE_TTL,
                   "failure_threshold": FAILURE_THRESHOLD,
                   "recovery_interval": RECOVERY_INTERVAL,
                   "per_call_timeout": PER_CALL_TIMEOUT,
                   "max_retries": MAX_RETRIES,
                   "graceful_timeout": GRACEFUL_TIMEOUT,
                   "proxy_auth": bool(PROXY_API_KEY),
                   "upstream_auth": bool(UPSTREAM_API_KEY),
                   "coalesce": COALESCE_ENABLED,
                   "rate_limit_per_min": RATE_LIMIT,
                   "log_json": LOG_JSON,
                   "cache_size_limit_mb": CACHE_SIZE_LIMIT // (1024*1024),
                   "evict_interval_s": EVICT_INTERVAL,
                   "disk_warn_pct": DISK_WARN_PCT,
                   "redis": _redis is not None,
                   "redis_url": REDIS_URL or None,
                   "async_solve": ASYNC_SOLVE_ENABLED},
        "disk": {**_filesystem_usage("/"),
                 "cache_mb": round(_disk_usage_bytes() / (1024*1024), 1)},
    })

# ---------------------------------------------------------------- batch solve
@app.post("/solve/batch")
async def p_solve_batch(request: Request) -> JSONResponse:
    """Solve multiple challenges in parallel. Body: {"tasks": [{...}, ...]}
    Returns results in the same order. Cache hits + coalescing make this
    very fast for repeated challenges — the key to 90+ solves/second."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    tasks = body.get("tasks", [])
    if not tasks or not isinstance(tasks, list):
        return JSONResponse({"error": "missing 'tasks' array"}, status_code=400)
    if len(tasks) > 500:
        return JSONResponse({"error": "too many tasks (max 500)"}, status_code=400)
    api_key = await check_proxy_auth(request)
    # fire all solves in parallel
    async def one(t):
        t.setdefault("widget_type", "managed")
        ckey = cache_key(t) if not t.get("proxy") else None
        return await coalesce_or_solve(ckey, do_solve, t, api_key=api_key)
    results_raw = await asyncio.gather(*[one(t) for t in tasks], return_exceptions=True)
    out = []
    for r in results_raw:
        if isinstance(r, JSONResponse):
            try:
                import json as _j
                d = _j.loads(r.body)
                d["_http"] = r.status_code
                out.append(d)
            except Exception:
                out.append({"error": "internal", "_http": r.status_code})
        elif isinstance(r, Exception):
            out.append({"error": str(r)[:80], "_http": 500})
        else:
            out.append({"error": "unknown", "_http": 500})
    ok = sum(1 for r in out if r.get("status") == "success")
    return JSONResponse({"results": out, "total": len(out), "ok": ok})

# ---------------------------------------------------------------- async solve (submit + poll)
_async_tasks: dict[str, dict] = {}  # task_id -> {status, result, error, created_at}

@app.post("/solve/async")
async def p_solve_async(request: Request) -> JSONResponse:
    """Submit a solve and get a task ID immediately. Poll /solve/result?id=...
    This decouples submit from completion — enables 90+ req/s submit rate
    even when the browser pool is saturated."""
    if not ASYNC_SOLVE_ENABLED:
        return JSONResponse({"error": "async solve disabled"}, status_code=400)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    for f in ("url", "sitekey"):
        if not body.get(f):
            return JSONResponse({"error": f"missing field: {f}"}, status_code=400)
    body.setdefault("widget_type", "managed")
    api_key = await check_proxy_auth(request)
    task_id = _uuid.uuid4().hex[:16]
    _async_tasks[task_id] = {"status": "processing", "result": None,
                             "error": None, "created_at": time.time()}

    async def _run():
        try:
            ckey = cache_key(body) if not body.get("proxy") else None
            result = await coalesce_or_solve(ckey, do_solve, body, api_key=api_key)
            if isinstance(result, JSONResponse):
                import json as _j
                _async_tasks[task_id]["result"] = _j.loads(result.body)
                _async_tasks[task_id]["status"] = "ready"
            else:
                _async_tasks[task_id]["error"] = "internal"
                _async_tasks[task_id]["status"] = "failed"
        except Exception as e:
            _async_tasks[task_id]["error"] = str(e)[:120]
            _async_tasks[task_id]["status"] = "failed"
        finally:
            _async_tasks[task_id]["completed_at"] = time.time()
            # cleanup old tasks after 5 minutes
            asyncio.create_task(_cleanup_async_task(task_id, 300))

    asyncio.create_task(_run())
    return JSONResponse({"task_id": task_id, "status": "processing",
                         "poll_url": f"/solve/result?id={task_id}"})

@app.get("/solve/result")
async def p_solve_result(id: str) -> JSONResponse:
    """Poll for an async solve result. Returns {status: processing|ready|failed, ...}"""
    task = _async_tasks.get(id)
    if not task:
        return JSONResponse({"error": "task not found"}, status_code=404)
    return JSONResponse(task)

async def _cleanup_async_task(task_id: str, delay: float):
    await asyncio.sleep(delay)
    _async_tasks.pop(task_id, None)

@app.post("/drain")
async def p_drain() -> JSONResponse:
    opened = 0
    for n in pool.nodes:
        async with n.breaker.cond:
            if n.breaker.state == Breaker.CLOSED:
                n.breaker.state = Breaker.OPEN
                n.breaker.opened_at = time.time()
                opened += 1
            n.breaker.cond.notify_all()
    return JSONResponse({"drained": opened, "total_nodes": len(pool.nodes)})

@app.post("/cache/clear")
async def p_cache_clear() -> JSONResponse:
    n = cache_clear_all()
    return JSONResponse({"cleared": n})

@app.post("/prewarm")
async def p_prewarm() -> JSONResponse:
    results = []
    for n in pool.nodes:
        ok = await prewarm_node(n)
        results.append({"node": n.idx, "ok": ok})
    return JSONResponse({"prewarm": results})

@app.get("/")
async def root() -> PlainTextResponse:
    return PlainTextResponse(
        "Lucid Solver Proxy v3 (multi-upstream LB + metrics + disk cache + auth)\n"
        "POST /solve, GET /health, /stats, /metrics, POST /drain, /cache/clear, /prewarm\n",
        media_type="text/plain")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("lucid_proxy:app", host="0.0.0.0", port=PORT,
                log_level=LOG_LEVEL.lower(),
                timeout_graceful_shutdown=int(GRACEFUL_TIMEOUT))
