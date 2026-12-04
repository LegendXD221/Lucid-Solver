#!/usr/bin/env python3
"""Final concurrency burst test against the (now-healthy) proxy."""
import asyncio, time, json
import httpx

PROXY = "http://127.0.0.1:8788"

async def one(c, body):
    t0 = time.perf_counter()
    r = await c.post(f"{PROXY}/solve", json=body, timeout=60)
    dt = (time.perf_counter()-t0)*1000
    d = r.json()
    return (r.status_code, dt, d.get("status") or d.get("error"), d.get("_cache"))

async def run_burst(n, body, label):
    async with httpx.AsyncClient() as c:
        t0 = time.perf_counter()
        res = await asyncio.gather(*[one(c, body) for _ in range(n)])
        wall = (time.perf_counter()-t0)*1000
    cache = sum(1 for r in res if r[3]=="hit")
    fresh = sum(1 for r in res if r[2]=="success" and r[3]!="hit")
    shed  = sum(1 for r in res if r[0]==503)
    fail  = sum(1 for r in res if r[0] in (502,500))
    times = sorted(r[1] for r in res)
    print(f"  {label:<22} N={n:>3} wall={wall/1000:5.2f}s  ok={fresh} cache={cache} shed={shed} fail={fail}  med={times[len(times)//2]:.0f}ms max={times[-1]:.0f}ms")

async def run_unique(n, label):
    bodies = [{"url":"https://example.com","sitekey":"1x00000000000000000000AA",
               "widget_type":"managed","cdata":f"{label}-{i}"} for i in range(n)]
    async with httpx.AsyncClient() as c:
        t0 = time.perf_counter()
        res = await asyncio.gather(*[one(c, b) for b in bodies])
        wall = (time.perf_counter()-t0)*1000
    ok    = sum(1 for r in res if r[2]=="success")
    shed  = sum(1 for r in res if r[0]==503)
    fail  = sum(1 for r in res if r[0] in (502,500))
    times = sorted(r[1] for r in res)
    print(f"  {label:<22} N={n:>3} wall={wall/1000:5.2f}s  ok={ok} shed={shed} fail={fail}  med={times[len(times)//2]:.0f}ms max={times[-1]:.0f}ms")

async def main():
    CACHED = {"url":"https://example.com","sitekey":"1x00000000000000000000AA","widget_type":"managed"}

    print("=== Concurrent burst, IDENTICAL challenges (cache should serve all) ===")
    await run_burst(8,   CACHED, "burst-8-cached")
    await run_burst(32,  CACHED, "burst-32-cached")
    await run_burst(128, CACHED, "burst-128-cached")

    print("\n=== Concurrent burst, all UNIQUE (concurrency=1 -> serialized via upstream slot) ===")
    await run_unique(8,  "burst-8-unique")

    print("\n=== Oversubscribed beyond MAX_QUEUE=16 with unique bodies (expect load shedding) ===")
    await run_unique(48, "burst-48-unique")

    async with httpx.AsyncClient() as c:
        s = (await c.get(f"{PROXY}/stats")).json()
    print("\n=== Final /stats ===")
    print(json.dumps({
        "requests_total": s["requests_total"],
        "cache": s["cache"],
        "upstream": s["upstream"],
        "load_shedding": s["load_shedding"],
        "breaker": s["breaker"],
    }, indent=2))

asyncio.run(main())
