#!/usr/bin/env bash
# Orchestrate: 10 mock solver nodes + the multi-upstream proxy, then run tests.
set -e
cd "$(dirname "$0")"
PY=/home/z/my-project/scripts

# Clean any old processes
pkill -f mock_node.py     2>/dev/null || true
pkill -f lucid_proxy.py   2>/dev/null || true
sleep 1

# Start 10 mock solver nodes with varied behavior
#  - nodes 0-6: 1500ms solve (typical fast solver)
#  - nodes 7-8: 3000ms solve (slower)
#  - node 9:    1500ms solve + 15% fail rate (flaky)
#  - node 0:    broken for first 8 seconds (to test per-node breaker)
mkdir -p /tmp/nodes
for i in $(seq 0 9); do
  PORT=$((9001 + i))
  case $i in
    0) SOLVE_MS=1500 FAIL_RATE=0 STARTUP_BREAK_S=8 ;;
    7|8) SOLVE_MS=3000 FAIL_RATE=0 STARTUP_BREAK_S=0 ;;
    9) SOLVE_MS=1500 FAIL_RATE=0.15 STARTUP_BREAK_S=0 ;;
    *) SOLVE_MS=1500 FAIL_RATE=0 STARTUP_BREAK_S=0 ;;
  esac
  PORT=$PORT NODE_IDX=$i SOLVE_MS=$SOLVE_MS FAIL_RATE=$FAIL_RATE STARTUP_BREAK_S=$STARTUP_BREAK_S \
    nohup python3 "$PY/mock_node.py" > "/tmp/nodes/node$i.log" 2>&1 &
done
echo "Started 10 mock nodes (PIDs: $(jobs -p | tr '\n' ' '))"
sleep 2

# Build comma-separated upstream list
UPS=""
for i in $(seq 0 9); do
  UPS="${UPS}http://127.0.0.1:$((9001+i)),"
done
UPS="${UPS%,}"

# Start the multi-upstream proxy
UPSTREAMS="$UPS" \
PER_NODE_CONCURRENCY=1 \
MAX_QUEUE=64 \
CACHE_TTL=280 \
PORT=8787 \
  nohup python3 "$PY/lucid_proxy.py" > /tmp/proxy.log 2>&1 &
PROXY_PID=$!
echo "Proxy PID=$PROXY_PID on :8787 with UPSTREAMS=$UPS"
sleep 4

echo ""
echo "=== /health ==="
curl -sS http://127.0.0.1:8787/health | python3 -m json.tool

echo ""
echo "=== Running parallelism test (20 concurrent unique solves) ==="
python3 "$PY/test_parallel.py" 20

echo ""
echo "=== Running larger parallelism test (40 concurrent unique solves) ==="
python3 "$PY/test_parallel.py" 40

echo ""
echo "=== Sample node logs (showing parallelism) ==="
for i in 0 1 5; do
  echo "--- node$i (first 8 log lines) ---"
  head -8 "/tmp/nodes/node$i.log"
done

# Leave everything running for further inspection
echo ""
echo "All processes still running. /health at http://127.0.0.1:8787/health"
echo "To stop: pkill -f mock_node.py; pkill -f lucid_proxy.py"
