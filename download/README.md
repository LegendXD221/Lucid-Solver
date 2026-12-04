# Lucid Solver Proxy v2 — Multi-Upstream Load Balancer

A resilient, fully-automatic, **multi-upstream load-balancing** front-door
for Cloudflare Turnstile solvers. Throws N concurrent solves at a pool of
solver instances and gets true N-way parallelism, with per-node circuit
breakers, auto-ejection, auto-recovery, and a shared token cache.

## Why v2

v1 was a single-upstream proxy: it shielded one solver from overload but
couldn't increase concurrency beyond what that one solver could handle
(1 concurrent solve, because each solver process holds a single Chrome
instance behind a lock — confirmed by EzSolver's `PersistentSolver._lock`
and IndraYuda13's `--thread N` worker pool design).

v2 turns the proxy into a **real load balancer** across N solver
instances. Effective concurrency = `N_upstreams × PER_NODE_CONCURRENCY`.
With 10 solver instances, you get 10 concurrent solves.

## Research-backed design

Deep web research (sources below) informed every decision:

| Decision | Source |
|---|---|
| 1 solve per solver process | EzSolver README confirms `PersistentSolver._lock` serializes solves; ~25-28 tokens/min/instance |
| Worker pool via `asyncio.Queue` | IndraYuda13/turnstile-solver-api uses this pattern with `--thread N` |
| Least-connections routing | matthewswong.com: "use least connections when request durations vary" — solves vary 2-60s |
| Per-node circuit breaker | Crawlbase postmortem: detect + classify + reroute; never trust HTTP 200 alone |
| ~180MB RAM per Chrome | EzSolver benchmarks: 170-180MB per persistent Chrome |
| 15-25 instances per server | dev.to/max_kurz: `(RAM - 2GB) / 500MB`, capped at 20-25 per box |
| Auto-prewarm on browser death | Upstream's own /health exposes `browser_alive` |

## Architecture

```
                  ┌────────────────────────────────────────────┐
clients ─ POST /solve ─▶  Lucid Proxy v2 (this file)
                  │   1. shared cache check (280s TTL)
                  │   2. atomic pick: least-connections healthy node
                  │      (pick_lock serializes the decision, not the solve)
                  │   3. acquire per-node slot
                  │   4. POST node/solve
                  │   5. on fail: retry on a DIFFERENT node (MAX_RETRIES)
                  │   6. on 200: cache + return
                  └───┬──────┬──────┬──────┬──────┬──────────────┘
                      ▼      ▼      ▼      ▼      ▼
                   node1  node2  node3  node4  node5  ... (N solvers)
                   each = 1 Chrome + 1 solve slot
                   => N concurrent solves total

  Per-node circuit breaker:   CLOSED ─▶ (3 fails) ─▶ OPEN ─▶ (8s) ─▶ HALF_OPEN ─▶ probe
                              │                                              │
                              │◀───────────── success ──────────────────────┘
                              │                                              │
                              │              fail ──────────────────▶ OPEN (re-eject)
```

## Verified performance

10 mock solver nodes (8×1500ms, 2×3000ms, 1×15% flaky), `PER_NODE_CONCURRENCY=1`:

| Test | N | Wall | Distribution | Parallelism |
|---|---|---|---|---|
| 20 concurrent unique | 20 | **6.06s** | 2 per node (perfect) | 9.03x |
| 50 concurrent unique | 50 | **15.09s** | 4-6 per node | 18.30x |
| 100 concurrent unique | 100 | **27.14s** | 9-11 per node | 35.88x |

Per-node breaker test (killed node3 mid-pool):
- 3 requests hit dead node3 → failed → retried on healthy nodes → **all 30 succeeded**
- After 3 failures, node3's breaker **OPENED → auto-ejected**
- Restarted node3 → after 8s recovery interval, next /solve triggered **HALF_OPEN probe**
- Probe succeeded → breaker **auto-CLOSED** → node3 back in pool

## Deploy: scale to N concurrent solves

### Option A — N solver processes on one box (simplest)

```bash
# Start 10 solver instances on ports 9001..9010
# Each = 1 Chrome (~180MB RAM) + 1 solve slot
for p in $(seq 9001 9010); do
  PORT=$p python solver.py &
done

# Start the proxy pointing at all 10
UPSTREAMS=http://127.0.0.1:9001,http://127.0.0.1:9002,...,http://127.0.0.1:9010 \
PER_NODE_CONCURRENCY=1 \
python3 lucid_proxy.py
```

Effective concurrency = 10 × 1 = **10 concurrent solves**.

RAM budget: 10 × 180MB = 1.8GB for solvers + ~100MB for proxy. Fits in a
4GB box. For 25 solvers: ~4.5GB — use an 8GB box (formula: `(RAM - 2GB) / 500MB`).

### Option B — N solver processes across M boxes (production)

```
  Box A (5 solvers, :9001-9005)  ─┐
  Box B (5 solvers, :9001-9005)  ─┼─▶  Lucid Proxy (this file)  ─▶  clients
  Box C (5 solvers, :9001-9005)  ─┘
```

```bash
UPSTREAMS=http://boxA:9001,http://boxA:9002,...,http://boxC:9005 \
PER_NODE_CONCURRENCY=1 \
python3 lucid_proxy.py
```

Effective concurrency = 15. Add/remove boxes by editing `UPSTREAMS` and
restarting the proxy — no solver restart needed.

### Option C — solver that itself supports N workers (best)

If your solver supports an internal worker pool (like
IndraYuda13/turnstile-solver-api with `--thread N`), set
`PER_NODE_CONCURRENCY=N` and list one URL per solver process. Effective
concurrency = `N_solvers × N_workers_per_solver`.

## Run the proxy

```bash
python3 lucid_proxy.py

# All config via env:
UPSTREAMS=http://127.0.0.1:9001,http://127.0.0.1:9002 \
PER_NODE_CONCURRENCY=1 \
MAX_QUEUE=32 \
CACHE_TTL=280 \
FAILURE_THRESHOLD=3 \
RECOVERY_INTERVAL=8 \
PER_CALL_TIMEOUT=60 \
MAX_RETRIES=2 \
PREWARM_POLL=20 \
PORT=8787 \
python3 lucid_proxy.py
```

## Use — drop-in replacement for upstream /solve

```bash
curl -X POST http://127.0.0.1:8787/solve \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com","sitekey":"0x4AAA...","widget_type":"managed"}'

curl http://127.0.0.1:8787/health    # proxy + per-node health
curl http://127.0.0.1:8787/stats     # per-node stats + aggregate
curl -X POST http://127.0.0.1:8787/drain          # open all breakers
curl -X POST http://127.0.0.1:8787/cache/clear    # local cache only
curl -X POST http://127.0.0.1:8787/prewarm        # prewarm all nodes
```

## Test it yourself

```bash
# Spin up 10 mock solver nodes + the proxy, run parallelism tests
bash orchestrate.sh

# Or run your own probe
python3 test_parallel.py 50    # 50 concurrent unique solves
```

The mocks log `in_flight=N` on each solve so you can visually confirm
parallelism in `/tmp/nodes/node*.log`.

## Files

| File | Purpose |
|---|---|
| `lucid_proxy.py` | The proxy itself (FastAPI + httpx + asyncio, ~450 LOC) |
| `mock_node.py` | Parameterized mock solver for testing (SOLVE_MS, FAIL_RATE, STARTUP_BREAK_S) |
| `orchestrate.sh` | Spins up 10 mocks + proxy + runs tests |
| `test_parallel.py` | Fires K concurrent unique solves, reports distribution + parallelism |

## Research sources

- https://github.com/IndraYuda13/turnstile-solver-api — asyncio.Queue worker pool, `--thread N`
- https://github.com/ismoiloffS/EzSolver — confirms 1 solve/instance, ~180MB/Chrome
- https://dev.to/max_kurz/running-headless-chrome-at-scale — 15-25 instances/server, RAM formula
- https://www.matthewswong.com/en/blog/load-balancing-algorithms-explained — least-connections for variable durations
- https://crawlbase.com/blog/solving-cloudflare-turnstile-a-technical-postmortem — detect + classify + reroute pattern
- https://playwright.dev/python/docs/browser-contexts — multiple isolated contexts per browser
- https://github.com/microsoft/playwright-python/issues/886 — concurrent browser launch patterns
