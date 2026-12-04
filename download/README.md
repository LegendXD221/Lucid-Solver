# Lucid Solver Proxy v3

Multi-upstream load-balancing front-door for Cloudflare Turnstile solvers.
Auto-starts with the solver via systemd or supervisord/Docker. No manual
launch needed.

## What's new in v3 (research-backed improvements)

| Feature | Source |
|---|---|
| Prometheus `/metrics` endpoint | [prometheus-fastapi-instrumentator](https://pypi.org/project/prometheus-fastapi-instrumentator/) — per-node breaker, in-flight, ok/fail counters |
| Persistent disk cache (SQLite) | [diskcache](https://grantjenks.com/docs/diskcache/) — tokens survive restarts within 280s TTL |
| API key forwarding (`X-API-Key`) | [FastAPI auth patterns](https://docs.fastapi-shield.asyncmove.com/examples/authentication_examples) — matches solver's `API_KEY` env |
| Weighted least-connections | [Load balancing algorithms](https://zylos.ai/research/2026-02-13-load-balancing-algorithms-strategies) — `;w=N` per upstream |
| Response-time-aware routing (EWMA) | [Least-connections + response time](https://scalewithchintan.com/blog/load-balancing-algorithms-when-to-use-which) |
| Graceful shutdown (SIGTERM drain) | [uvicorn graceful shutdown](https://uvicorn.dev/server-behavior) — `--timeout-graceful-shutdown` |

## Auto-start (no manual launch)

### Docker (recommended)

The Dockerfile's CMD now runs supervisord, which auto-starts BOTH the solver
and the proxy:

```dockerfile
CMD ["/usr/bin/supervisord", "-c", "/etc/supervisord.conf"]
```

Both processes auto-start on container boot and auto-restart on crash.
The proxy points at `http://127.0.0.1:8000` (the solver in the same container).

```bash
docker build -t lucid-solver .
docker run -p 8000:8000 -p 8787:8787 lucid-solver
# Solver: http://localhost:8000/solve  (direct)
# Proxy:  http://localhost:8787/solve  (load-balanced, cached, metrics)
```

### systemd (bare-metal VPS)

```bash
sudo cp lucid-solver.service lucid-proxy.service /etc/systemd/system/
sudo cp scripts/lucid_proxy.py /opt/lucid-solver/
sudo systemctl daemon-reload
sudo systemctl enable --now lucid-solver
sudo systemctl enable --now lucid-proxy   # auto-starts after solver
journalctl -u lucid-proxy -f
```

The proxy unit has `After=lucid-solver.service` so it starts only after the
solver is up. Both auto-start on boot.

## Architecture

```
                  ┌────────────────────────────────────────────────┐
clients ─ POST /solve ─▶  Lucid Proxy v3 (port 8787)
                  │   1. disk cache check (survives restarts)
                  │   2. auth: check PROXY_API_KEY, forward X-API-Key
                  │   3. atomic pick: weighted least-connections + EWMA
                  │   4. per-node circuit breaker (auto-eject + recover)
                  │   5. retry on DIFFERENT node on failure
                  │   6. cache + Prometheus metrics + return
                  └───┬────────┬────────┬────────┬────────┬──────────┘
                      ▼        ▼        ▼        ▼        ▼
                   solver    solver    solver    solver    solver
                   :8000     :8001     :8002     :8003     :8004
                   each = WORKERS x POOL_SIZE concurrent solves
                   => N x (W x P) total concurrent solves
```

## Deploy for 10+ concurrent solves

### Option A — one solver instance (simplest)

The solver itself supports `WORKERS × POOL_SIZE` concurrent solves (default
4 × 2 = 8). Point the proxy at it:

```bash
# .env
WORKERS=5
POOL_SIZE=2
PORT=8000

# Proxy env
UPSTREAMS=http://127.0.0.1:8000
PER_NODE_CONCURRENCY=10  # = WORKERS × POOL_SIZE
```

Effective concurrency = 10. No need to run multiple solver processes.

### Option B — N solver instances (scale beyond one box)

```bash
# Start 5 solver instances on ports 8001..8005
for p in $(seq 8001 8005); do
  PORT=$p WORKERS=2 POOL_SIZE=2 python -m uvicorn solver.api:app --port $p &
done

# Proxy points at all 5, with weights for heterogeneous hardware
UPSTREAMS=http://127.0.0.1:8001;w=2,http://127.0.0.1:8002,http://127.0.0.1:8003,http://127.0.0.1:8004,http://127.0.0.1:8005 \
PER_NODE_CONCURRENCY=4 \
python3 lucid_proxy.py
```

Effective concurrency = 5 × 4 = 20. The `;w=2` gives the beefier node double
the traffic.

## Verified performance (v3)

5 mock nodes (node0 weight=2, others weight=1), 20 concurrent unique solves:

```
wall=10.59s  all 20 succeeded  parallelism=8.01x
distribution: node0=7  node1=4  node2=3  node3=3  node4=3
```

Disk cache persistence: solve → kill proxy → restart → same solve = **cache
hit** (token served from SQLite, no upstream call).

Graceful shutdown: SIGTERM → "draining in-flight" → "all in-flight drained"
→ clean exit (no killed requests).

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/solve` | Drop-in replacement for upstream /solve |
| GET | `/health` | Proxy + per-node health, breaker state, in-flight |
| GET | `/stats` | Full counters, per-node stats, config |
| GET | `/metrics` | Prometheus format (gauges + counters per node) |
| POST | `/drain` | Open all breakers (stop accepting work) |
| POST | `/cache/clear` | Clear local + disk cache |
| POST | `/prewarm` | Prewarm all upstream nodes |

## Configuration (env vars)

| Var | Default | Purpose |
|---|---|---|
| `UPSTREAMS` | `https://solver.bypassx.de5.net` | Comma-sep URLs, optional `;w=N` weight |
| `PER_NODE_CONCURRENCY` | 1 | Parallel calls per upstream |
| `MAX_QUEUE` | 32 | Total admission bound |
| `CACHE_TTL` | 280 | Token cache TTL (seconds) |
| `CACHE_DIR` | `/tmp/lucid_proxy_cache` | Disk cache directory (SQLite) |
| `FAILURE_THRESHOLD` | 3 | Per-node fails before ejection |
| `RECOVERY_INTERVAL` | 8 | Seconds between half-open probes |
| `PER_CALL_TIMEOUT` | 60 | One upstream attempt timeout |
| `MAX_RETRIES` | 2 | Retries on different nodes |
| `GRACEFUL_TIMEOUT` | 30 | Shutdown drain timeout |
| `PROXY_API_KEY` | (empty) | If set, proxy requires X-API-Key |
| `UPSTREAM_API_KEY` | (empty) | Forwarded to upstream solver |
| `METRICS_ENABLED` | 1 | Expose /metrics endpoint |
| `PORT` | 8787 | Proxy listen port |

## Files

| File | Purpose |
|---|---|
| `scripts/lucid_proxy.py` | The proxy (v3, ~550 LOC) |
| `scripts/mock_node.py` | Parameterized mock solver for testing |
| `scripts/orchestrate.sh` | Spins up mocks + proxy + runs tests |
| `scripts/test_parallel.py` | Fires K concurrent unique solves |
| `lucid-proxy.service` | systemd unit (auto-start after solver) |
| `supervisord.conf` | Docker process manager (solver + proxy) |
| `Dockerfile` | Updated to run supervisord |
| `requirements.txt` | Includes httpx, prometheus-client, diskcache |
