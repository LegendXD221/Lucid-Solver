#!/usr/bin/env python3
"""
Lucid Solver Proxy v2 — multi-upstream load-balancing front-door.

WHY
---
A single Turnstile solver process can only do 1 concurrent solve (each
holds a Chrome instance behind a lock). To get N concurrent solves you
must run N solver processes and load-balance between them.

This proxy is that load balancer. It:

  * Accepts a POOL of upstream solver URLs (comma-separated UPSTREAMS).
  * Routes each /solve to the upstream with the FEWEST in-flight requests
    (least-connections — correct for variable-duration solves).
  * Maintains a PER-UPSTREAM circuit breaker: a wedged node is auto-ejected
    and traffic continues to the healthy ones.
  * On a node failure, RETRIES ON A DIFFERENT NODE (not the same one).
  * Shares one 280s token cache across the whole pool (tokens are
    deterministic per challenge, so any node can serve any cached token).
  * Auto-prewarms every upstream on startup and when its /health reports
    browser_alive=false.
  * Load-sheds when the whole pool is saturated (503 + Retry-After).

ARCHITECTURE
------------
                  ┌──────────────────────────────────────┐
clients ─ POST /solve ─▶  Lucid Proxy (this file)
                  │   1. cache check (shared)
                  │   2. pick least-connections healthy node
                  │   3. acquire per-node slot
                  │   4. POST node/solve
                  │   5. on fail: try different node (MAX_RETRIES)
                  │   6. on 200: cache + return
                  └─────┬──────┬──────┬──────┬──────┬─────┘
                        ▼      ▼      ▼      ▼      ▼
                     node1  node2  node3  node4  node5  ... (N solvers)
                     each = 1 Chrome + 1 solve slot
                     => N concurrent solves total

DEPLOY (example: 10 concurrent solves)
--------------------------------------
  # Start 10 solver instances on ports 9001..9010 (each = 1 Chrome, ~180MB)
  for p in $(seq 9001 9010); do
    python solver.py --port $p &
  done

  # Start the proxy pointing at all 10
  UPSTREAMS=http://127.0.0.1:9001,http://127.0.0.1:9002,...,http://127.0.0.1:9010 \
  PER_NODE_CONCURRENCY=1 \
  python3 lucid_proxy.py

Effective concurrency = N_upstreams × PER_NODE_CONCURRENCY = 10 × 1 = 10.

ENV
---
  UPSTREAMS              comma-separated URLs (required; replaces UPSTREAM)
  PER_NODE_CONCURRENCY   parallel calls per upstream (default 1)
  MAX_QUEUE              total admission bound across pool (default 32)
  QUEUE_TIMEOUT          s, wait for a slot (default 30)
  CACHE_TTL              s, shared token cache (default 280)
  FAILURE_THRESHOLD      per-node consecutive fails before ejection (default 3)
  RECOVERY_INTERVAL      s between per-node half-open probes (default 8)
  PER_CALL_TIMEOUT       s, one upstream attempt (default 60)
  MAX_RETRIES            retries on different nodes before giving up (default 2)
  PREWARM_POLL           s, per-node background health poll (default 20)
  PORT                   proxy listen port (default 8787)
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

# ---------------------------------------------------------------- config
UPSTREAMS           = [u.strip().rstrip("/") for u in os.getenv("UPSTREAMS", "https://solver.bypassx.de5.net").split(",") if u.strip()]
PER_NODE_CONCURRENCY= int(os.getenv("PER_NODE_CONCURRENCY", "1"))
MAX_QUEUE           = int(os.getenv("MAX_QUEUE", "32"))
QUEUE_TIMEOUT       = float(os.getenv("QUEUE_TIMEOUT", "30"))
CACHE_TTL           = int(os.getenv("CACHE_TTL", "280"))
FAILURE_THRESHOLD   = int(os.getenv("FAILURE_THRESHOLD", "3"))
RECOVERY_INTERVAL   = float(os.getenv("RECOVERY_INTERVAL", "8"))
PER_CALL_TIMEOUT    = float(os.getenv("PER_CALL_TIMEOUT", "60"))
MAX_RETRIES         = int(os.getenv("MAX_RETRIES", "2"))
PREWARM_POLL        = float(os.getenv("PREWARM_POLL", "20"))
PORT                = int(os.getenv("PORT", "8787"))
LOG_LEVEL           = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(level=LOG_LEVEL,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s")
log = logging.getLogger("lucid-proxy")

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
    def __init__(self, url: str, idx: int) -> None:
        self.url = url; self.idx = idx
        self.breaker = Breaker()
        self.slots = asyncio.Semaphore(PER_NODE_CONCURRENCY)
        self.in_flight = 0  # coroutines that WANT this slot (held OR waiting)
        self.stats = NodeStats()
        self.alive_browser = None  # last known browser_alive
    async def healthy(self) -> bool:
        return not await self.breaker.is_open()
    def mark_busy(self) -> None:
        """Increment demand counter. Called while holding pick_lock."""
        self.in_flight += 1
    async def wait_slot(self) -> None:
        """Block until a slot is free. Called AFTER releasing pick_lock."""
        await self.slots.acquire()
    def release_slot(self) -> None:
        self.slots.release()
        self.in_flight -= 1

class Pool:
    def __init__(self, urls: list[str]) -> None:
        self.nodes: list[Upstream] = [Upstream(u, i) for i, u in enumerate(urls)]
        self.queue_slots = asyncio.Semaphore(MAX_QUEUE)
        self.pick_lock = asyncio.Lock()  # serializes pick+decide, not the solve itself
    async def pick_and_acquire(self, exclude: set[int] = set()) -> Optional[Upstream]:
        """Atomically pick the least-loaded healthy node and mark it busy.

        The pick_lock ensures concurrent requests distribute across nodes
        instead of all racing to the same one. The lock is released BEFORE
        blocking on the slot, so other requests can keep picking."""
        async with self.pick_lock:
            candidates = []
            for n in self.nodes:
                if n.idx in exclude: continue
                # skip open breakers unless it's time for a half-open probe
                if await n.breaker.is_open():
                    allowed = await n.breaker.try_acquire_probe()
                    if not allowed: continue
                candidates.append(n)
            if not candidates: return None
            candidates.sort(key=lambda n: (n.in_flight, n.stats.requests))
            node = candidates[0]
            node.mark_busy()  # increment in_flight WHILE holding lock
        # lock released — now block on the slot (may yield to event loop)
        await node.wait_slot()
        return node
    async def all_open(self) -> bool:
        for n in self.nodes:
            if not await n.breaker.is_open(): return False
        return True

# globals
stats_global = {"requests_total": 0, "cache_hits": 0, "cache_misses": 0,
                "shed": 0, "all_nodes_open": 0}
cache: dict[str, CacheEntry] = {}
pool: Pool | None = None
client: httpx.AsyncClient | None = None

# ---------------------------------------------------------------- helpers
def cache_key(body: dict) -> str:
    fields = ("url","sitekey","widget_type","action","cdata",
              "theme","size","language","appearance","execution")
    raw = "|".join(f"{f}={body.get(f) or ''}" for f in fields)
    return hashlib.sha256(raw.encode()).hexdigest()

def cache_get(key: str) -> Optional[CacheEntry]:
    e = cache.get(key)
    if not e: return None
    if e.expires_at < time.time():
        cache.pop(key, None); return None
    return e

async def call_node(node: Upstream, body: dict) -> tuple[int, dict]:
    assert client is not None
    try:
        r = await client.post(f"{node.url}/solve", json=body, timeout=PER_CALL_TIMEOUT)
        try: data = r.json()
        except Exception: data = {"error": f"non-json, http {r.status_code}"}
        return r.status_code, data
    except httpx.TimeoutException:
        return 0, {"error": "timeout", "_kind": "timeout"}
    except httpx.HTTPError as e:
        return 0, {"error": f"http: {e!r}", "_kind": "http"}
    except Exception as e:
        return 0, {"error": f"{e!r}", "_kind": "other"}

async def node_health(node: Upstream) -> dict | None:
    assert client is not None
    try:
        r = await client.get(f"{node.url}/health", timeout=10)
        return r.json() if r.status_code == 200 else {"_http": r.status_code}
    except Exception as e:
        return {"_error": str(e)[:120]}

async def prewarm_node(node: Upstream) -> bool:
    assert client is not None
    try:
        r = await client.post(f"{node.url}/prewarm", timeout=15)
        return r.status_code == 200
    except Exception:
        return False

# ---------------------------------------------------------------- solve flow
async def do_solve(body: dict) -> JSONResponse:
    stats_global["requests_total"] += 1

    # 1. shared cache
    use_cache = not body.get("proxy")
    key = cache_key(body) if use_cache else None
    if key:
        cached = cache_get(key)
        if cached:
            stats_global["cache_hits"] += 1
            out = dict(cached.body); out["_cache"] = "hit"
            return JSONResponse(out)
    stats_global["cache_misses"] += 1

    # 2. admission control
    try:
        await asyncio.wait_for(pool.queue_slots.acquire(), timeout=QUEUE_TIMEOUT)
    except asyncio.TimeoutError:
        stats_global["shed"] += 1
        return JSONResponse({"error": "queue full", "retry_after": 2},
                            status_code=503, headers={"Retry-After": "2"})
    try:
        # 3. retry loop across DIFFERENT nodes
        tried: set[int] = set()
        last_status, last_body, last_node_url = 0, {}, None
        for attempt in range(MAX_RETRIES + 1):
            # if all nodes are open, fail fast
            if await pool.all_open():
                stats_global["all_nodes_open"] += 1
                return JSONResponse(
                    {"error": "all upstream nodes unhealthy", "retry_after": int(RECOVERY_INTERVAL)},
                    status_code=503,
                    headers={"Retry-After": str(int(RECOVERY_INTERVAL))})

            # atomic pick + acquire (handles half-open probe gating too)
            node = await pool.pick_and_acquire(exclude=tried)
            if node is None:
                # no fresh node available; allow re-trying already-tried ones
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
                status, data = await call_node(node, body)
                last_status, last_body, last_node_url = status, data, node.url
                kind = data.get("_kind")
                if kind == "timeout":
                    node.stats.timeout += 1; node.stats.fail += 1
                    node.stats.last_fail = time.time()
                    await node.breaker.record_failure()
                    tried.add(node.idx); continue
                if status == 0:
                    node.stats.fail += 1; node.stats.last_fail = time.time()
                    await node.breaker.record_failure()
                    tried.add(node.idx); continue
                if status >= 500:
                    node.stats.s5xx += 1; node.stats.fail += 1
                    node.stats.last_fail = time.time()
                    await node.breaker.record_failure()
                    tried.add(node.idx); continue
                if status == 200 and data.get("status") == "success":
                    node.stats.ok += 1; node.stats.last_ok = time.time()
                    await node.breaker.record_success()
                    if key:
                        cache[key] = CacheEntry(
                            token=data.get("token",""), body=data,
                            expires_at=time.time() + CACHE_TTL)
                    out = dict(data)
                    out["_cache"] = "miss"; out["_attempts"] = attempt + 1
                    out["_node"] = f"node{node.idx}"
                    return JSONResponse(out)
                # non-success status (e.g. {"status":"failed"})
                node.stats.fail += 1; node.stats.last_fail = time.time()
                await node.breaker.record_failure()
                tried.add(node.idx); continue
            finally:
                node.release_slot()

        # exhausted retries
        return JSONResponse(
            {"error": "all retries exhausted",
             "last_status": last_status,
             "last_body": last_body,
             "last_node": last_node_url,
             "retry_after": int(RECOVERY_INTERVAL)},
            status_code=502,
            headers={"Retry-After": str(int(RECOVERY_INTERVAL))})
    finally:
        pool.queue_slots.release()

# ---------------------------------------------------------------- background loops
async def per_node_health_loop(node: Upstream) -> None:
    assert client is not None
    log.info("health poll started for node%d (%s)", node.idx, node.url)
    await asyncio.sleep(2)
    while True:
        try:
            h = await node_health(node)
            if h:
                ba = h.get("browser_alive")
                if ba is not None:
                    node.alive_browser = ba
                if ba is False:
                    log.warning("node%d browser_alive=false -> prewarm", node.idx)
                    await prewarm_node(node)
        except Exception as e:
            log.warning("node%d health poll error: %r", node.idx, e)
        await asyncio.sleep(PREWARM_POLL)

async def per_node_recovery_loop(node: Upstream) -> None:
    """When node breaker is OPEN, periodically poll health + prewarm."""
    assert client is not None
    while True:
        await asyncio.sleep(RECOVERY_INTERVAL)
        if await node.healthy(): continue
        log.warning("node%d breaker %s -> poll + prewarm", node.idx, node.breaker.state)
        h = await node_health(node)
        if h and h.get("browser_alive") is True:
            await prewarm_node(node)
        elif h and h.get("browser_alive") is False:
            await prewarm_node(node)

# ---------------------------------------------------------------- app
app = FastAPI(title="Lucid Solver Proxy v2", version="2.0.0")

@app.on_event("startup")
async def _startup() -> None:
    global pool, client
    client = httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=10.0))
    pool = Pool(UPSTREAMS)
    log.warning("proxy up: %d upstream nodes, per_node_concurrency=%d, "
                "max_queue=%d, cache_ttl=%d, effective_concurrency=%d",
                len(pool.nodes), PER_NODE_CONCURRENCY, MAX_QUEUE, CACHE_TTL,
                len(pool.nodes) * PER_NODE_CONCURRENCY)
    for n in pool.nodes:
        asyncio.create_task(per_node_health_loop(n))
        asyncio.create_task(per_node_recovery_loop(n))
        # initial prewarm
        ok = await prewarm_node(n)
        log.info("node%d prewarm (%s): %s", n.idx, n.url, "ok" if ok else "failed")

@app.on_event("shutdown")
async def _shutdown() -> None:
    if client: await client.aclose()

@app.post("/solve")
async def p_solve(request: Request) -> JSONResponse:
    try: body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    for f in ("url","sitekey"):
        if not body.get(f):
            return JSONResponse({"error": f"missing field: {f}"}, status_code=400)
    body.setdefault("widget_type", "managed")
    return await do_solve(body)

@app.get("/health")
async def p_health() -> JSONResponse:
    nodes = []
    for n in pool.nodes:
        nodes.append({
            "idx": n.idx, "url": n.url,
            "breaker": n.breaker.state, "failures": n.breaker.failures,
            "in_flight": n.in_flight,
            "browser_alive": n.alive_browser,
            "ok": n.stats.ok, "fail": n.stats.fail,
        })
    return JSONResponse({
        "proxy": {
            "status": "ok",
            "nodes": len(pool.nodes),
            "effective_concurrency": len(pool.nodes) * PER_NODE_CONCURRENCY,
            "queue_free": pool.queue_slots._value if hasattr(pool.queue_slots,"_value") else None,
            "cache_size": len(cache),
        },
        "nodes": nodes,
    })

@app.get("/stats")
async def p_stats() -> JSONResponse:
    nodes = []
    for n in pool.nodes:
        s = n.stats
        nodes.append({
            "idx": n.idx, "url": n.url,
            "breaker": n.breaker.state, "failures": n.breaker.failures,
            "in_flight": n.in_flight, "alive_browser": n.alive_browser,
            "requests": s.requests, "ok": s.ok, "fail": s.fail,
            "s5xx": s.s5xx, "timeout": s.timeout,
            "retries_received": s.retries_received,
            "last_ok": s.last_ok, "last_fail": s.last_fail,
        })
    total_ok = sum(n.stats.ok for n in pool.nodes)
    total_fail = sum(n.stats.fail for n in pool.nodes)
    return JSONResponse({
        "global": stats_global,
        "cache": {"size": len(cache),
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
                   "max_retries": MAX_RETRIES},
    })

@app.post("/drain")
async def p_drain() -> JSONResponse:
    """Open breakers on all nodes — stops new work."""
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
    n = len(cache); cache.clear()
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
        "Lucid Solver Proxy v2 (multi-upstream load balancer)\n"
        "POST /solve, GET /health, /stats, POST /drain, /cache/clear, /prewarm\n",
        media_type="text/plain")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("lucid_proxy:app", host="0.0.0.0", port=PORT, log_level=LOG_LEVEL.lower())
