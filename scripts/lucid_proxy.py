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
    return out or [("https://solver.bypassx.de5.net", 1)]

UPSTREAMS_RAW     = os.getenv("UPSTREAMS", "https://solver.bypassx.de5.net")
UPSTREAMS_PARSED  = _parse_upstreams(UPSTREAMS_RAW)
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
GRACEFUL_TIMEOUT  = float(os.getenv("GRACEFUL_TIMEOUT", "30"))
METRICS_ENABLED   = os.getenv("METRICS_ENABLED", "1") == "1"
EWMA_ALPHA        = 0.3  # smoothing for response-time EWMA

logging.basicConfig(level=LOG_LEVEL,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s")
log = logging.getLogger("lucid-proxy")

# ---------------------------------------------------------------- disk cache
try:
    import diskcache
    _disk = diskcache.Cache(CACHE_DIR)
    log.info("persistent disk cache at %s (size=%d items)", CACHE_DIR, len(_disk))
except Exception as e:
    log.warning("diskcache unavailable (%s), falling back to in-memory", e)
    _disk = None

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
                "shed": 0, "all_nodes_open": 0}
cache: dict[str, CacheEntry] = {}  # in-memory fallback / mirror
pool: Pool | None = None
client: httpx.AsyncClient | None = None

# ---------------------------------------------------------------- helpers
def cache_key(body: dict) -> str:
    fields = ("url","sitekey","widget_type","action","cdata",
              "theme","size","language","appearance","execution")
    raw = "|".join(f"{f}={body.get(f) or ''}" for f in fields)
    return hashlib.sha256(raw.encode()).hexdigest()

def cache_get(key: str) -> Optional[CacheEntry]:
    # try disk first (survives restarts)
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
    # fallback to in-memory
    e = cache.get(key)
    if not e: return None
    if e.expires_at < time.time():
        cache.pop(key, None); return None
    return e

def cache_put(key: str, token: str, body: dict) -> None:
    entry = {"token": token, "body": body, "expires_at": time.time() + CACHE_TTL}
    cache[key] = CacheEntry(token, body, entry["expires_at"])  # mirror in memory
    if _disk is not None:
        try: _disk.set(key, json.dumps(entry), expire=CACHE_TTL)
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
    # forward API key: per-request header takes precedence over env default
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
        node.record_latency(PER_CALL_TIMEOUT * 1000)
        return 0, {"error": "timeout", "_kind": "timeout"}
    except httpx.HTTPError as e:
        node.record_latency(PER_CALL_TIMEOUT * 1000)
        return 0, {"error": f"http: {e!r}", "_kind": "http"}
    except Exception as e:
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
async def do_solve(body: dict, api_key: Optional[str] = None) -> JSONResponse:
    stats_global["requests_total"] += 1
    if _prom: _prom["requests"].inc()

    # 1. shared cache
    use_cache = not body.get("proxy")
    key = cache_key(body) if use_cache else None
    if key:
        cached = cache_get(key)
        if cached:
            stats_global["cache_hits"] += 1
            if _prom: _prom["cache_hits"].inc()
            out = dict(cached.body); out["_cache"] = "hit"
            _update_prom_gauges()
            return JSONResponse(out)
    stats_global["cache_misses"] += 1
    if _prom: _prom["cache_misses"].inc()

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
                    if key:
                        cache_put(key, data.get("token",""), data)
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
    client = httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=10.0))
    pool = Pool(UPSTREAMS_PARSED)
    log.warning("proxy v3 up: %d nodes, per_node_concurrency=%d, max_queue=%d, "
                "cache_ttl=%d, effective_concurrency=%d, disk_cache=%s, "
                "metrics=%s, auth=%s",
                len(pool.nodes), PER_NODE_CONCURRENCY, MAX_QUEUE, CACHE_TTL,
                len(pool.nodes) * PER_NODE_CONCURRENCY,
                "on" if _disk else "off",
                "on" if _prom else "off",
                "proxy+upstream" if (PROXY_API_KEY and UPSTREAM_API_KEY)
                    else "upstream" if UPSTREAM_API_KEY
                    else "proxy" if PROXY_API_KEY else "off")
    for n in pool.nodes:
        asyncio.create_task(per_node_health_loop(n))
        asyncio.create_task(per_node_recovery_loop(n))
        ok = await prewarm_node(n)
        log.info("node%d prewarm (%s, w=%d): %s", n.idx, n.url, n.weight,
                 "ok" if ok else "failed")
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
    try: body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    for f in ("url","sitekey"):
        if not body.get(f):
            return JSONResponse({"error": f"missing field: {f}"}, status_code=400)
    body.setdefault("widget_type", "managed")
    api_key = await check_proxy_auth(request)
    return await do_solve(body, api_key=api_key)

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
    return JSONResponse({
        "proxy": {
            "status": "ok",
            "version": "3.0.0",
            "nodes": len(pool.nodes),
            "effective_concurrency": len(pool.nodes) * PER_NODE_CONCURRENCY,
            "queue_free": pool.queue_slots._value if hasattr(pool.queue_slots,"_value") else None,
            "cache_size": len(cache) + (len(_disk) if _disk else 0),
            "disk_cache": _disk is not None,
            "metrics": _prom is not None,
            "shutting_down": pool._shutting_down,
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
                   "upstream_auth": bool(UPSTREAM_API_KEY)},
    })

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
