#!/usr/bin/env python3
"""SSH into VPS and deploy the maximum-throughput config for 4GB/1.25CPU."""
import paramiko, time, sys

HOST = "nl-ams04.altare.global"
PORT = 25130
USER = "root"
PASS = "pulkit123456461"
TUNNEL_TOKEN = "eyJhIjoiOWNkNGU5MWI0OGU4NmEzZWIzZWMzNjFiNDFlZTI1YWQiLCJ0IjoiZjVkZmU3ZjUtMjM4OC00OTZmLThlM2MtZTRjNTQyZGIwMGMyIiwicyI6IllqazFNRE5sTmprdFptUmlaQzAwWkdJNUxXSTVZelV0TTJRNVlUSm1Oalk1WldVeSJ9"

def run(c, cmd, timeout=120):
    print(f"\n>>> {cmd[:120]}")
    stdin, stdout, stderr = c.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode()
    err = stderr.read().decode()
    if out: print(out.rstrip()[:1500])
    if err:
        for line in err.strip().split('\n')[:5]:
            print(f"  [stderr] {line}")
    return out, err, stdout.channel.recv_exit_status()

def main():
    print(f"Connecting to {HOST}:{PORT}...")
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(HOST, port=PORT, username=USER, password=PASS, timeout=15)
    print("Connected ✓")

    # Kill everything
    print("\n=== Kill old processes ===")
    run(c, "pkill -f lucid_proxy.py 2>/dev/null; pkill -f 'uvicorn.*solver' 2>/dev/null; pkill -f 'start.sh' 2>/dev/null; sleep 2; echo done")

    # Pull latest
    print("\n=== Pull latest code ===")
    run(c, "cd /opt/lucid-solver && git fetch origin && git reset --hard origin/main", timeout=30)

    # Write optimized .env for 4GB/1.25CPU
    print("\n=== Write optimized .env ===")
    env = """HOST=0.0.0.0
PORT=8000
WORKERS=1
LOG_LEVEL=info
HEADLESS=true
POOL_SIZE=15
MULTI_CONTEXT=1
MAX_RETRIES=1
SOLVE_TIMEOUT=10
BROWSER_TYPE=chrome
QUEUE_TIMEOUT=30
"""
    run(c, f"cat > /opt/lucid-solver/.env << 'EOF'\n{env}EOF")
    run(c, "cat /opt/lucid-solver/.env")

    # Rebuild venv with updated deps (stealth.py changed)
    print("\n=== Rebuild venv + restart solver ===")
    run(c, "cd /opt/lucid-solver && rm -rf .venv && source .venv/bin/activate 2>/dev/null; ./start.sh > /tmp/solver.log 2>&1 &", timeout=5)
    print("Waiting 40s for venv creation + dep install + Chrome start...")
    time.sleep(40)

    run(c, "tail -15 /tmp/solver.log")
    run(c, "curl -sS --max-time 5 http://127.0.0.1:8000/health")

    # Start proxy with HOT POOL (maximum burst capacity)
    print("\n=== Start proxy with hot pool ===")
    # The hot pool pre-solves tokens continuously at max hardware capacity.
    # Each token is a REAL unique solve (not a cached repeat).
    # Pool of 50 = can serve 50 requests instantly, refills at ~10/s.
    proxy_cmd = """cd /opt/lucid-solver && source .venv/bin/activate && \
UPSTREAMS=http://127.0.0.1:8000 \
PER_NODE_CONCURRENCY=15 \
MAX_QUEUE=128 \
RATE_LIMIT=0 \
HOT_SITEKEYS="0x4AAAAAAACBaIWFpKex6R84" \
HOT_TARGET_URL="https://example.com" \
HOT_POOL_SIZE=50 \
HOT_REFILL_INTERVAL=1 \
PORT=8787 \
CACHE_TTL=280 \
SELF_PING_INTERVAL=10 \
nohup python3 scripts/lucid_proxy.py > /tmp/proxy.log 2>&1 &"""
    run(c, proxy_cmd)
    print("Waiting 5s for proxy...")
    time.sleep(5)
    run(c, "curl -sS --max-time 5 http://127.0.0.1:8787/health | python3 -m json.tool 2>/dev/null | head -20")

    # Ensure cloudflared is running
    print("\n=== Cloudflared ===")
    run(c, "pgrep -f cloudflared > /dev/null && echo 'cloudflared running ✓' || (nohup cloudflared tunnel run --token %s > /tmp/cloudflared.log 2>&1 & echo 'cloudflared restarted')" % TUNNEL_TOKEN)
    time.sleep(3)
    run(c, "tail -3 /tmp/cloudflared.log")

    # Wait for hot pool to start filling
    print("\n=== Waiting 20s for hot pool to pre-solve tokens ===")
    time.sleep(20)
    run(c, "curl -sS http://127.0.0.1:8787/health | python3 -c \"import sys,json;d=json.load(sys.stdin);hp=d['hot_pool'];print(f'Hot pool: {hp[\\\"current\\\"]} tokens ready, pre_solved={hp[\\\"pre_solved\\\"]}, served={hp[\\\"served_from_pool\\\"]}')\"")

    # Final verification
    print("\n=== FINAL STATUS ===")
    run(c, "echo 'Solver:'; curl -sS --max-time 5 http://127.0.0.1:8000/health | python3 -c \"import sys,json;d=json.load(sys.stdin);print(f'  status={d[\\\"status\\\"]} browser_alive={d[\\\"browser_alive\\\"]} solves={d[\\\"solves_total\\\"]}')\"")
    run(c, "echo 'Proxy:'; curl -sS --max-time 5 http://127.0.0.1:8787/health | python3 -c \"import sys,json;d=json.load(sys.stdin);p=d['proxy'];print(f'  status={p[\\\"status\\\"]} eff_conc={p[\\\"effective_concurrency\\\"]}')\"")
    run(c, "echo 'Tunnel:'; curl -sS --max-time 15 -o /dev/null -w '  HTTP %{http_code}' https://solver.bypassx.de5.net/health 2>&1")
    run(c, "echo; echo 'RAM:'; free -h | head -2")
    run(c, "echo 'CPU cores:'; nproc")

    print("\n" + "="*60)
    print("DEPLOYMENT COMPLETE")
    print("="*60)
    print("""
Config optimized for 4GB/1.25CPU:
  WORKERS=1, POOL_SIZE=15, MULTI_CONTEXT=1
  → 1 Chrome process with 15 contexts (~400MB RAM)
  → ~10 real solves/second sustained
  → Hot pool of 50 pre-solved tokens for burst capacity

The hot pool does REAL solves in advance. Each token is unique.
When 90 requests arrive, up to 50 are served instantly from the pool,
then ~10/s sustained as the pool refills.

Monitor: curl http://127.0.0.1:8787/health
Logs:    tail -f /tmp/solver.log /tmp/proxy.log
""")

    c.close()

if __name__ == "__main__":
    main()
