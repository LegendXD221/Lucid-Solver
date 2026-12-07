#!/usr/bin/env python3
"""Standalone solve server using subprocess for each solve.

This replaces the complex solver when running on Python 3.14 where
patchright's sync API conflicts with asyncio.

Each solve runs in a fresh subprocess — no greenlet/thread issues.
"""
import os, sys, json, subprocess, time, threading
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI(title="Lucid Subprocess Solver", version="1.0.0")

SOLVE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "solve_subprocess.py")
DISPLAY = os.environ.get("DISPLAY", ":99")
SOLVE_TIMEOUT = int(os.environ.get("SOLVE_TIMEOUT", "30"))

_stats = {"solves_total": 0, "solves_ok": 0, "solves_fail": 0, "uptime": time.time()}

def solve_via_subprocess(body: dict) -> dict:
    """Run solve in a fresh subprocess."""
    env = dict(os.environ, DISPLAY=DISPLAY)
    try:
        r = subprocess.run(
            [sys.executable, SOLVE_SCRIPT, json.dumps(body)],
            capture_output=True, text=True, timeout=SOLVE_TIMEOUT, env=env,
            cwd=os.path.dirname(SOLVE_SCRIPT)
        )
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout.strip())
        return {"token": None, "status": "failed",
                "error": f"subprocess error: {r.stderr[:200]}",
                "elapsed_ms": 0, "attempts": 1,
                "widget_type": body.get("widget_type", "managed"),
                "proxy_used": None}
    except subprocess.TimeoutExpired:
        return {"token": None, "status": "failed", "error": "timeout",
                "elapsed_ms": SOLVE_TIMEOUT * 1000, "attempts": 1,
                "widget_type": body.get("widget_type", "managed"),
                "proxy_used": None}
    except Exception as e:
        return {"token": None, "status": "failed", "error": str(e)[:200],
                "elapsed_ms": 0, "attempts": 1,
                "widget_type": body.get("widget_type", "managed"),
                "proxy_used": None}

@app.post("/solve")
async def solve(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    if not body.get("url") or not body.get("sitekey"):
        return JSONResponse({"error": "missing url or sitekey"}, status_code=400)
    body.setdefault("widget_type", "managed")

    _stats["solves_total"] += 1
    result = solve_via_subprocess(body)
    if result.get("status") == "success":
        _stats["solves_ok"] += 1
    else:
        _stats["solves_fail"] += 1
    return JSONResponse(result)

@app.get("/health")
async def health():
    return JSONResponse({
        "status": "ok",
        "uptime": time.time() - _stats["uptime"],
        "solves_total": _stats["solves_total"],
        "auth_enabled": False,
        "browser_alive": True,
        "cache": {"size": 0, "hits": 0, "misses": 0, "hit_rate": 0.0, "ttl_seconds": 280},
    })

@app.get("/stats")
async def stats():
    return JSONResponse(_stats)

@app.post("/prewarm")
async def prewarm():
    return JSONResponse({"ok": True})

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
                log_level="info")
