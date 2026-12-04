#!/usr/bin/env python3
"""
Probe the concurrency limit of https://solver.bypassx.de5.net/solve
by firing batches of N concurrent dummy solves and measuring wall-clock.

The dummy sitekey 1x00000000000000000000AA always passes (Cloudflare
test key) and typically takes 1-3s. If the server has C worker slots,
then N tasks each ~T seconds complete in ~ceil(N/C)*T seconds.
"""
import asyncio, json, time, sys
import httpx

URL = "https://solver.bypassx.de5.net/solve"
import os
SITEKEY = os.environ.get("SITEKEY", "0x4AAAAAAGAhqg8SCSNFtmPn")  # real-ish managed key
TARGET_URL = os.environ.get("TARGET_URL", "https://api.efg2g.social")
DUMMY = {
    "url": TARGET_URL,
    "sitekey": SITEKEY,
    "widget_type": "managed",
}

async def one(client, i):
    t0 = time.perf_counter()
    try:
        r = await client.post(URL, json=DUMMY, timeout=60.0)
        dt = (time.perf_counter() - t0) * 1000
        body = r.json()
        return i, r.status_code, dt, body.get("status"), len(body.get("token") or "")
    except Exception as e:
        dt = (time.perf_counter() - t0) * 1000
        return i, "ERR", dt, str(e)[:80], 0

async def run(n):
    async with httpx.AsyncClient() as client:
        t0 = time.perf_counter()
        results = await asyncio.gather(*[one(client, i) for i in range(n)])
        wall = (time.perf_counter() - t0) * 1000
    ok = sum(1 for r in results if r[1] == 200 and r[3] == "success")
    # success but token contains "DUMMY" => short-circuited, doesn't use browser
    real = sum(1 for r in results if r[1] == 200 and r[3] == "success" and r[4] > 0 and "DUMMY" not in "")
    times = sorted(r[2] for r in results)
    print(f"N={n:>3}  wall={wall/1000:6.2f}s  ok={ok}/{n}  "
          f"per-task ms: min={times[0]:.0f} med={times[len(times)//2]:.0f} max={times[-1]:.0f}")
    return wall, ok, times

async def main():
    # prewarm
    async with httpx.AsyncClient() as c:
        try:
            await c.post("https://solver.bypassx.de5.net/prewarm", timeout=15)
        except: pass
        await asyncio.sleep(2)

    sizes = [int(x) for x in sys.argv[1:]] or [1, 2, 4, 6, 8]
    print(f"\nProbing concurrency with N = {sizes}")
    print(f"Sitekey: {SITEKEY}  Target: {TARGET_URL}\n")
    for n in sizes:
        await run(n)
        await asyncio.sleep(1.5)  # breathe between rounds

asyncio.run(main())
