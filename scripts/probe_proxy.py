#!/usr/bin/env python3
"""Hammer the proxy with concurrent /solve calls and show how it behaves."""
import asyncio, time, sys, json
import httpx

PROXY = "http://127.0.0.1:8787"

async def one(c, i, body):
    t0 = time.perf_counter()
    try:
        r = await c.post(f"{PROXY}/solve", json=body, timeout=90.0)
        dt = (time.perf_counter() - t0) * 1000
        try: data = r.json()
        except: data = {"_raw": r.text[:120]}
        return (i, r.status_code, dt, data.get("status") or data.get("error") or "?",
                bool(data.get("token")), data.get("_cache"))
    except Exception as e:
        return (i, "ERR", (time.perf_counter()-t0)*1000, str(e)[:60], False, None)

async def batch(n, body, label=""):
    async with httpx.AsyncClient() as c:
        t0 = time.perf_counter()
        res = await asyncio.gather(*[one(c, i, body) for i in range(n)])
        wall = (time.perf_counter()-t0)*1000
    by_kind = {}
    for r in res:
        k = (r[1], r[3], r[5])
        by_kind[k] = by_kind.get(k, 0) + 1
    print(f"  [{label}] N={n}  wall={wall/1000:6.2f}s")
    for k,v in sorted(by_kind.items(), key=lambda x:-x[1]):
        print(f"      http={k[0]:<4} status={k[1]:<30} cache={k[2]}  x {v}")
    times = sorted(r[2] for r in res)
    print(f"      per-task ms: min={times[0]:.0f} med={times[len(times)//2]:.0f} max={times[-1]:.0f}")

async def main():
    # Body that targets a real Turnstile sitekey. Even if upstream is wedged,
    # this exercises the proxy's circuit-breaker + recovery logic.
    body = {
        "url": "https://example.com",
        "sitekey": "1x00000000000000000000AA",  # dummy — would normally return instantly
        "widget_type": "managed",
    }

    print("=== Phase 1: warm-up, serial (N=1) ===")
    await batch(1, body, "warmup")

    print("\n=== Phase 2: concurrent burst N=8 (identical challenges; cache should serve most) ===")
    await batch(8, body, "burst-8")

    print("\n=== Phase 3: concurrent burst N=16 ===")
    await batch(16, body, "burst-16")

    print("\n=== Phase 4: concurrent burst N=32 (above MAX_QUEUE=16 -> expect 503 load shedding) ===")
    await batch(32, body, "burst-32-oversubscribed")

    print("\n=== Phase 5: mix of unique + repeat to show cache vs fresh ===")
    # 8 unique (different sitekeys) — all need fresh solves (will fail if upstream wedged)
    async with httpx.AsyncClient() as c:
        tasks = []
        for i in range(8):
            b = {"url": f"https://example{i}.com", "sitekey": "1x00000000000000000000AA",
                 "widget_type": "managed", "cdata": str(i)}  # different cdata -> different cache key
            tasks.append(one(c, i, b))
        t0 = time.perf_counter()
        res = await asyncio.gather(*tasks)
        wall = (time.perf_counter()-t0)*1000
    print(f"  [unique-8] wall={wall/1000:6.2f}s")
    by_kind = {}
    for r in res:
        k = (r[1], r[3])
        by_kind[k] = by_kind.get(k, 0) + 1
    for k,v in sorted(by_kind.items(), key=lambda x:-x[1]):
        print(f"      http={k[0]:<4} status={k[1]:<30} x {v}")

    # proxy stats
    async with httpx.AsyncClient() as c:
        r = await c.get(f"{PROXY}/stats")
        print("\n=== Proxy /stats after probe ===")
        print(json.dumps(r.json(), indent=2))

asyncio.run(main())
