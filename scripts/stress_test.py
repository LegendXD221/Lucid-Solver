#!/usr/bin/env python3
"""Heavy stress test for lucid_proxy. Hammers with mixed workloads to find bugs.

Workloads:
  1. 200 concurrent UNIQUE solves (fresh, must hit upstream)
  2. 200 concurrent IDENTICAL solves (coalescing + cache should dedup)
  3. 100 concurrent solves with MIXED cdata (50% unique, 50% repeat)
  4. Malformed requests (missing fields, bad JSON, huge body)
  5. Burst of 500 concurrent to saturate MAX_QUEUE (expect some 503s)
  6. Kill a node mid-burst (expect breaker to open, retries to succeed)
"""
import asyncio, time, json, sys, random, string, httpx

PROXY = "http://127.0.0.1:8787"
SITEKEY = "0x4AAAAAAACBaIWFpKex6R84"

def rid(): return "".join(random.choices(string.ascii_lowercase, k=6))

async def solve(c, body, timeout=120):
    t0 = time.perf_counter()
    try:
        r = await c.post(f"{PROXY}/solve", json=body, timeout=timeout)
        dt = (time.perf_counter()-t0)*1000
        try: d = r.json()
        except: d = {"_raw": r.text[:80]}
        return (r.status_code, dt, d.get("status") or d.get("error") or "?",
                d.get("_cache"), d.get("_attempts", 0), d.get("_node"))
    except Exception as e:
        return ("ERR", (time.perf_counter()-t0)*1000, str(e)[:60], None, 0, None)

def summarize(results, label):
    by_code = {}
    by_cache = {"hit": 0, "miss": 0, "coalesced": 0}
    by_node = {}
    errors = []
    times = []
    for r in results:
        code = str(r[0])
        by_code[code] = by_code.get(code, 0) + 1
        cache = r[3] or "miss"
        if cache in by_cache: by_cache[cache] += 1
        else: by_cache[cache] = by_cache.get(cache, 0) + 1
        node = r[5] or "cache/err"
        by_node[node] = by_node.get(node, 0) + 1
        times.append(r[1])
        if r[0] not in (200,) and r[0] != "ERR":
            if len(errors) < 3:
                errors.append(f"http={r[0]} status={r[2][:50]}")
        elif r[0] == "ERR":
            if len(errors) < 3:
                errors.append(f"ERR: {r[2][:50]}")
    times.sort()
    n = len(results)
    print(f"\n--- {label} (N={n}) ---")
    print(f"  wall: min={times[0]:.0f}ms med={times[n//2]:.0f}ms max={times[-1]:.0f}ms")
    print(f"  http codes: {dict(sorted(by_code.items()))}")
    print(f"  cache: hit={by_cache['hit']} miss={by_cache['miss']} coalesced={by_cache['coalesced']}")
    if errors:
        print(f"  sample errors: {errors}")

async def workload(c, bodies, label, timeout=120):
    t0 = time.perf_counter()
    res = await asyncio.gather(*[solve(c, b, timeout=timeout) for b in bodies])
    wall = time.perf_counter() - t0
    print(f"\n{'='*60}")
    print(f"{label}  wall={wall:.2f}s  N={len(bodies)}")
    summarize(res, label)
    return res

async def main():
    async with httpx.AsyncClient() as c:
        # --- 1. 200 concurrent UNIQUE ---
        bodies = [{"url":"https://example.com","sitekey":SITEKEY,
                   "widget_type":"managed","cdata":f"unique-{i}"} for i in range(200)]
        await workload(c, bodies, "200 UNIQUE (fresh solves, coalesce off)")

        # --- 2. 200 concurrent IDENTICAL ---
        bodies = [{"url":"https://example.com","sitekey":SITEKEY,
                   "widget_type":"managed","cdata":"identical-test"}] * 200
        await workload(c, bodies, "200 IDENTICAL (coalesce + cache)")

        # --- 3. 100 MIXED ---
        bodies = []
        for i in range(100):
            if i % 2 == 0:
                bodies.append({"url":"https://example.com","sitekey":SITEKEY,
                               "widget_type":"managed","cdata":f"mix-{i}"})
            else:
                bodies.append({"url":"https://example.com","sitekey":SITEKEY,
                               "widget_type":"managed","cdata":"identical-test"})
        await workload(c, bodies, "100 MIXED (50% unique + 50% repeat)")

        # --- 4. Malformed requests ---
        print(f"\n{'='*60}")
        print("MALFORMED REQUESTS")
        bad_bodies = [
            {"url":"https://example.com"},  # missing sitekey
            {"sitekey":SITEKEY},  # missing url
            {"url":"https://example.com","sitekey":SITEKEY,"widget_type":"INVALID_TYPE"},
            {"url":"","sitekey":""},
        ]
        for b in bad_bodies:
            r = await solve(c, b, timeout=10)
            print(f"  {str(b)[:60]:<60} -> http={r[0]} status={r[2][:30]}")

        # Bad JSON
        try:
            r = await c.post(f"{PROXY}/solve", content="not json{{{", timeout=10)
            print(f"  bad json                                            -> http={r.status_code}")
        except Exception as e:
            print(f"  bad json                                            -> ERR: {e}")

        # --- 5. 500 concurrent to saturate MAX_QUEUE ---
        bodies = [{"url":"https://example.com","sitekey":SITEKEY,
                   "widget_type":"managed","cdata":f"saturate-{i}"} for i in range(500)]
        res = await workload(c, bodies, "500 SATURATE (expect some 503 shed)", timeout=180)

        # --- 6. Final stats ---
        r = await c.get(f"{PROXY}/stats")
        print(f"\n{'='*60}")
        print("FINAL /stats")
        d = r.json()
        print(json.dumps({
            "global": d["global"],
            "cache": d["cache"],
            "coalescing": d["coalescing"],
            "aggregate_upstream": d["aggregate_upstream"],
        }, indent=2))
        print("\nPer-node:")
        for n in d["nodes"]:
            print(f"  node{n['idx']}: ok={n['ok']:>4} fail={n['fail']:>3} "
                  f"breaker={n['breaker']:<10} ewma={n['ewma_latency_ms']:.0f}ms "
                  f"in_flight={n['in_flight']}")

asyncio.run(main())
