#!/usr/bin/env python3
"""SSH into the Altare VPS and set up everything from scratch."""
import paramiko
import time
import sys

HOST = "nl-ams04.altare.global"
PORT = 25130
USER = "root"
PASS = "pulkit123456461"
TUNNEL_TOKEN = "eyJhIjoiOWNkNGU5MWI0OGU4NmEzZWIzZWMzNjFiNDFlZTI1YWQiLCJ0IjoiZjVkZmU3ZjUtMjM4OC00OTZmLThlM2MtZTRjNTQyZGIwMGMyIiwicyI6IllqazFNRE5sTmprdFptUmlaQzAwWkdJNUxXSTVZelV0TTJRNVlUSm1Oalk1WldVeSJ9"

def run(client, cmd, timeout=120, quiet=False):
    """Run a command and return stdout."""
    if not quiet:
        print(f"\n>>> {cmd}")
    stdin, stdout, stderr = client.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode()
    err = stderr.read().decode()
    exit_code = stdout.channel.recv_exit_status()
    if out and not quiet:
        print(out.rstrip()[:2000])
    if err and not quiet:
        # print stderr but don't treat all stderr as error (some tools use stderr for info)
        for line in err.strip().split('\n')[:10]:
            print(f"  [stderr] {line}")
    return out, err, exit_code

def main():
    print(f"=== Connecting to {USER}@{HOST}:{PORT} ===")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(HOST, port=PORT, username=USER, password=PASS, timeout=15)
        print("Connected ✓\n")
    except Exception as e:
        print(f"Connection FAILED: {e}")
        sys.exit(1)

    # 1. Check OS + basics
    print("=" * 60)
    print("1. SYSTEM CHECK")
    print("=" * 60)
    run(client, "uname -a")
    run(client, "cat /etc/os-release | head -3")
    run(client, "free -h | head -2")
    run(client, "df -h / | tail -1")
    run(client, "python3 --version")
    run(client, "which git wget curl cloudflared 2>/dev/null || echo 'some tools missing'")

    # 2. Install system deps
    print("\n" + "=" * 60)
    print("2. INSTALL SYSTEM DEPS")
    print("=" * 60)
    run(client, "apt-get update -qq && apt-get install -y -qq python3 python3-pip python3-venv git wget curl xvfb", timeout=180)
    run(client, "python3 --version")

    # 3. Clone the repo
    print("\n" + "=" * 60)
    print("3. CLONE REPO")
    print("=" * 60)
    run(client, "rm -rf /opt/lucid-solver")
    run(client, "git clone https://github.com/LegendXD221/Lucid-Solver.git /opt/lucid-solver", timeout=60)
    run(client, "ls /opt/lucid-solver/")

    # 4. Create .env
    print("\n" + "=" * 60)
    print("4. CREATE .env")
    print("=" * 60)
    env_content = """HOST=0.0.0.0
PORT=8000
WORKERS=2
LOG_LEVEL=info
HEADLESS=true
POOL_SIZE=10
MULTI_CONTEXT=1
MAX_RETRIES=2
SOLVE_TIMEOUT=15
BROWSER_TYPE=chrome
QUEUE_TIMEOUT=60
"""
    run(client, f"cat > /opt/lucid-solver/.env << 'ENVEOF'\n{env_content}ENVEOF")
    run(client, "cat /opt/lucid-solver/.env")

    # 5. Install Chrome
    print("\n" + "=" * 60)
    print("5. INSTALL CHROME")
    print("=" * 60)
    run(client, """wget -q https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb -O /tmp/chrome.deb && \
dpkg -i /tmp/chrome.deb || apt-get install -f -y -qq && \
rm -f /tmp/chrome.deb && \
google-chrome --version""", timeout=120)

    # 6. Start the solver
    print("\n" + "=" * 60)
    print("6. START SOLVER")
    print("=" * 60)
    run(client, "cd /opt/lucid-solver && chmod +x start.sh && nohup ./start.sh > /tmp/solver.log 2>&1 &")
    print("Solver starting (waiting 30s for deps install + Chrome launch)...")
    time.sleep(30)
    run(client, "tail -10 /tmp/solver.log")
    run(client, "curl -sS --max-time 5 http://127.0.0.1:8000/health || echo 'solver not ready yet'")

    # 7. Start the proxy
    print("\n" + "=" * 60)
    print("7. START PROXY")
    print("=" * 60)
    proxy_cmd = f"""cd /opt/lucid-solver && \
source .venv/bin/activate && \
pip install -q httpx prometheus-client diskcache redis paramiko 2>/dev/null; \
UPSTREAMS=http://127.0.0.1:8000 \
PER_NODE_CONCURRENCY=20 \
MAX_QUEUE=256 \
RATE_LIMIT=0 \
HOT_SITEKEYS="" \
HOT_TARGET_URL="" \
HOT_POOL_SIZE=10 \
PORT=8787 \
nohup python3 scripts/lucid_proxy.py > /tmp/proxy.log 2>&1 &"""
    run(client, proxy_cmd)
    print("Proxy starting (waiting 5s)...")
    time.sleep(5)
    run(client, "curl -sS --max-time 5 http://127.0.0.1:8787/health | python3 -m json.tool 2>/dev/null || echo 'proxy not ready yet'")
    run(client, "tail -5 /tmp/proxy.log")

    # 8. Install + start cloudflared
    print("\n" + "=" * 60)
    print("8. CLOUDFLARE TUNNEL")
    print("=" * 60)
    run(client, """wget -q https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -O /usr/local/bin/cloudflared && \
chmod +x /usr/local/bin/cloudflared && \
cloudflared --version""")
    run(client, f"nohup cloudflared tunnel run --token {TUNNEL_TOKEN} > /tmp/cloudflared.log 2>&1 &")
    print("Tunnel starting (waiting 5s)...")
    time.sleep(5)
    run(client, "tail -10 /tmp/cloudflared.log")

    # 9. Verify everything
    print("\n" + "=" * 60)
    print("9. FINAL VERIFICATION")
    print("=" * 60)
    run(client, "echo '--- Solver :8000 ---'; curl -sS --max-time 5 http://127.0.0.1:8000/health | python3 -m json.tool 2>/dev/null || echo 'NOT READY'")
    run(client, "echo '--- Proxy :8787 ---'; curl -sS --max-time 5 http://127.0.0.1:8787/health | python3 -m json.tool 2>/dev/null || echo 'NOT READY'")
    run(client, "echo '--- Tunnel ---'; curl -sS --max-time 15 -o /dev/null -w 'HTTP %{http_code}' https://solver.bypassx.de5.net/health 2>&1 || echo 'TUNNEL NOT READY'")

    print("\n" + "=" * 60)
    print("SETUP COMPLETE")
    print("=" * 60)
    print("Solver:  http://127.0.0.1:8000")
    print("Proxy:   http://127.0.0.1:8787")
    print("Tunnel:  https://solver.bypassx.de5.net")
    print("\nLogs:")
    print("  solver:      tail -f /tmp/solver.log")
    print("  proxy:       tail -f /tmp/proxy.log")
    print("  cloudflared: tail -f /tmp/cloudflared.log")

    client.close()

if __name__ == "__main__":
    main()
