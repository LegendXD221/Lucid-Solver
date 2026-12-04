#!/usr/bin/env python3
"""End-to-end auto-recovery test.

Polls the proxy with one /solve per second for ~35s. The mock upstream
flips from broken to healthy at t=20s. We should see:
  t=0..~3s   : upstream broken -> failures accumulate -> breaker opens
  t=~3..~20s : breaker OPEN -> all /solve return 503 fast
  t=~20s     : mock turns healthy; recovery loop probes; breaker closes
  t=20..35s  : /solve returns 200 with tokens (and cache serves repeats)
"""
import asyncio, time, json
import httpx

PROXY = "http://127.0.0.1:8788"
BODY = {"url":"https://example.com","sitekey":"1x00000000000000000000AA","widget_type":"managed"}

async def step(c, t):
    t0 = time.perf_counter()
    try:
        r = await c.post(f"{PROXY}/solve", json=BODY, timeout=15.0)
        dt = (time.perf_counter()-t0)*1000
        try: data = r.json()
        except: data = {"_raw": r.text[:60]}
        st = data.get("status") or data.get("error") or "?"
        cached = data.get("_cache")
        return (t, r.status_code, dt, st, cached)
    except Exception as e:
        return (t, "ERR", (time.perf_counter()-t0)*1000, str(e)[:40], None)

async def stats(c):
    try:
        r = await c.get(f"{PROXY}/stats", timeout=5.0)
        d = r.json()
        return (d["breaker"]["state"], d["upstream"]["ok"], d["upstream"]["fail"],
                d["load_shedding"]["shed"], d["cache"]["size"])
    except Exception as e:
        return ("err", 0, 0, 0, 0)

async def main():
    print(f"{'t':>4} {'http':>4} {'ms':>6}  {'status':<32} {'breaker':<10} ok/fail shed cache")
    print("-"*90)
    async with httpx.AsyncClient() as c:
        start = time.perf_counter()
        for i in range(35):
            t = time.perf_counter() - start
            r = await step(c, t)
            br, ok, fail, shed, cs = await stats(c)
            tag = ""
            if r[3] == "success" and r[4] == "hit": tag = "CACHE"
            elif r[3] == "success": tag = "FRESH"
            elif r[1] == 503: tag = "shed"
            elif r[1] == 502: tag = "fail"
            print(f"{t:4.1f} {str(r[1]):>4} {r[2]:6.0f}  {r[3]:<32} {br:<10} {ok}/{fail} {shed:>4} {cs:>4}  {tag}")
            await asyncio.sleep(1.0)

asyncio.run(main())
