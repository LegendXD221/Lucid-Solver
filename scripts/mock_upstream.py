#!/usr/bin/env python3
"""Mock upstream solver that's broken for the first BREAK_SECONDS, then healthy.

Used to prove the proxy's auto-recovery: breaker should OPEN while broken,
then auto-CLOSE the moment the mock starts returning 200s — no manual
intervention, no restart.
"""
import os, time, json
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn

BREAK_SECONDS = int(os.getenv("BREAK_SECONDS", "20"))
PORT = int(os.getenv("PORT", "9999"))

app = FastAPI()
START = time.time()

def broken() -> bool:
    return (time.time() - START) < BREAK_SECONDS

@app.post("/solve")
async def solve(req: Request):
    body = await req.json()
    if broken():
        return JSONResponse({"error": "wedged"}, status_code=500)
    # healthy path: return a token (cached-style dummy)
    return JSONResponse({
        "token": f"tok.{hash(json.dumps(body, sort_keys=True)) & 0xffffffff:x}",
        "elapsed_ms": 50,
        "status": "success",
        "attempts": 1,
        "widget_type": body.get("widget_type", "managed"),
        "proxy_used": None,
        "error": None,
    })

@app.post("/prewarm")
async def prewarm():
    return JSONResponse({"ok": True} if not broken() else {"ok": False}, status_code=200)

@app.get("/health")
async def health():
    return JSONResponse({
        "status": "ok",
        "uptime": time.time() - START,
        "solves_total": 0,
        "browser_alive": True,  # always claims alive, like real upstream
        "cache": {"size": 0, "hits": 0, "misses": 0, "hit_rate": 0.0, "ttl_seconds": 280},
    })

@app.get("/stats")
async def stats():
    return JSONResponse({"broken": broken(), "elapsed_s": time.time() - START})

if __name__ == "__main__":
    uvicorn.run("mock_upstream:app", host="127.0.0.1", port=PORT, log_level="warning")
