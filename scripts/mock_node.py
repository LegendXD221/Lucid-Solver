#!/usr/bin/env python3
"""Parameterized mock Turnstile solver.

Spin up N copies with different behaviors to simulate a real pool of
solver instances. Each copy logs in-flight count so we can visually
verify that the proxy is actually parallelizing across nodes.

ENV
---
  PORT            listen port
  NODE_IDX        integer id for logging
  SOLVE_MS        simulated solve latency (default 1500)
  FAIL_RATE       0..1 probability of returning 500 on each solve (default 0)
  STARTUP_BREAK_S be broken for this many seconds after start, then heal (default 0)
  LOG_LEVEL       uvicorn log level (default warning)
"""
import os, time, asyncio, random
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn

PORT            = int(os.getenv("PORT", "9000"))
NODE_IDX        = int(os.getenv("NODE_IDX", "0"))
SOLVE_MS        = int(os.getenv("SOLVE_MS", "1500"))
FAIL_RATE       = float(os.getenv("FAIL_RATE", "0"))
STARTUP_BREAK_S = int(os.getenv("STARTUP_BREAK_S", "0"))

app = FastAPI()
START = time.time()
_in_flight = 0
_lock = asyncio.Lock()

def broken_now() -> bool:
    return (time.time() - START) < STARTUP_BREAK_S

@app.post("/solve")
async def solve(req: Request):
    global _in_flight
    body = await req.json()
    if broken_now():
        return JSONResponse({"error": "wedged"}, status_code=500)
    async with _lock:
        _in_flight += 1
    cur = _in_flight
    # visible log line so we can SEE parallelism
    print(f"[node{NODE_IDX}] solve start  in_flight={cur}  sitekey={body.get('sitekey','')[:14]}  cdata={body.get('cdata','-')}", flush=True)
    try:
        await asyncio.sleep(SOLVE_MS / 1000.0)
        if FAIL_RATE and random.random() < FAIL_RATE:
            print(f"[node{NODE_IDX}] solve FAIL   in_flight={cur}", flush=True)
            return JSONResponse({"error": "transient"}, status_code=500)
        token = f"tok.node{NODE_IDX}.{hash(str(body)) & 0xffffffffff:x}"
        print(f"[node{NODE_IDX}] solve ok     in_flight={cur}  ms={SOLVE_MS}", flush=True)
        return JSONResponse({
            "token": token, "elapsed_ms": SOLVE_MS, "status": "success",
            "attempts": 1, "widget_type": body.get("widget_type", "managed"),
            "proxy_used": None, "error": None,
        })
    finally:
        async with _lock:
            _in_flight -= 1

@app.post("/prewarm")
async def prewarm():
    return JSONResponse({"ok": True})

@app.get("/health")
async def health():
    return JSONResponse({
        "status": "ok", "uptime": time.time() - START,
        "browser_alive": True,
        "cache": {"size": 0, "hits": 0, "misses": 0, "hit_rate": 0.0, "ttl_seconds": 280},
    })

@app.get("/stats")
async def stats():
    return JSONResponse({"in_flight": _in_flight, "solve_ms": SOLVE_MS,
                         "fail_rate": FAIL_RATE, "broken": broken_now()})

if __name__ == "__main__":
    print(f"[node{NODE_IDX}] listening on :{PORT}  solve_ms={SOLVE_MS} fail_rate={FAIL_RATE} startup_break={STARTUP_BREAK_S}s", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
