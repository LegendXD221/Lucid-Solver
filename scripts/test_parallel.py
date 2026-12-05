#!/usr/bin/env python3
"""Verify N-way parallelism across the proxy's multi-upstream pool."""
import asyncio, time, sys, json, os, random, string
import httpx

PROXY = os.getenv("PROXY", "http://127.0.0.1:8787")
K = int(sys.argv[1]) if len(sys.argv) > 1 else 20
RUN_ID = "".join(random.choices(string.ascii_lowercase, k=6))

async def one(c, i):
    body = {"url":"https://example.com","sitekey":"0x4AAAAAAACBaIWFpKex6R84",
            "widget_type":"managed","cdata":f"run-{RUN_ID}-{i}"}
    t0 = time.perf_counter()
    try:
        r = await c.post(f"{PROXY}/solve", json=body, timeout=120)
        dt = (time.perf_counter()-t0)*1000
        d = r.json()
        return (i, r.status_code, dt, d.get("status") or d.get("error"),
                d.get("_node"), d.get("_attempts"), d.get("_cache"))
    except Exception as e:
        return (i, "ERR", (time.perf_counter()-t0)*1000, str(e)[:60], None, 0, None)

async def main():
    print(f"=== Firing {K} concurrent /solve with unique cdata (run_id={RUN_ID}) ===")
    async with httpx.AsyncClient() as c:
        t0 = time.perf_counter()
        res = await asyncio.gather(*[one(c, i) for i in range(K)])
        wall = time.perf_counter() - t0

    by_node = {}; by_status = {}; by_attempts = {}
    cache_hit = 0; cache_miss = 0; total_dt = 0
    for r in res:
        n = r[4] or "(no node — cache/err)"
        by_node[n] = by_node.get(n, 0) + 1
        s = (r[1], r[3])
        by_status[s] = by_status.get(s, 0) + 1
        a = r[5] or 0
        by_attempts[a] = by_attempts.get(a, 0) + 1
        if r[6] == "hit": cache_hit += 1
        else: cache_miss += 1
        total_dt += r[2]

    print(f"\n--- Result ---")
    print(f"  wall time:           {wall:.2f}s")
    print(f"  requests:            {K}")
    print(f"  cache:               hit={cache_hit} miss={cache_miss}")
    print(f"  sum of per-task ms:  {total_dt/1000:.2f}s")
    if wall > 0:
        print(f"  effective parallelism = sum/wall = {total_dt/1000/wall:.2f}x")
    print(f"\n  per-node distribution:")
    for n in sorted(by_node.keys()):
        print(f"    {n}: {by_node[n]} solves")
    print(f"\n  by (http, status):")
    for k,v in sorted(by_status.items(), key=lambda x:-x[1]):
        print(f"    http={k[0]} status={k[1]:<24}  x {v}")
    print(f"\n  by attempts (1 = first node succeeded, 2+ = retried on different node):")
    for k,v in sorted(by_attempts.items()):
        print(f"    {k} attempt(s): {v}")

    async with httpx.AsyncClient() as c:
        s = (await c.get(f"{PROXY}/stats")).json()
    print(f"\n--- Proxy /stats ---")
    print(json.dumps({
        "global": s["global"],
        "aggregate_upstream": s["aggregate_upstream"],
        "effective_concurrency": s["config"]["effective_concurrency"],
        "nodes_summary": [{"idx":n["idx"],"ok":n["ok"],"fail":n["fail"],
                           "in_flight":n["in_flight"],"breaker":n["breaker"],
                           "browser_alive":n["alive_browser"]} for n in s["nodes"]],
    }, indent=2))

asyncio.run(main())
