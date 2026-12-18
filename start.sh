#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Lucid Turnstile Solver - launch script
# Auto-creates a Python venv (avoids PEP 668 externally-managed-environment
# errors on Debian 12+/Ubuntu 23+), installs pinned deps, and boots uvicorn.
# Used both as the Docker CMD and the systemd ExecStart.
# ---------------------------------------------------------------------------
set -euo pipefail

cd "$(dirname "$0")"

# Load .env if present and export into our environment.  systemd users should
# prefer EnvironmentFile= instead; this is a convenience for bare-metal runs.
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-8000}"
WORKERS="${WORKERS:-4}"
LOG_LEVEL="${LOG_LEVEL:-info}"
# Force lowercase — uvicorn rejects 'INFO', only accepts 'info'
LOG_LEVEL="${LOG_LEVEL,,}"
VENV_DIR="${VENV_DIR:-.venv}"

# --- Raise file descriptor limit (fixes "Too many open files" from Chrome) ---
ulimit -n 65536 2>/dev/null || true
# Raise inotify watches (Chrome/patchright opens many files)
if sysctl -w fs.inotify.max_user_watches=524288 2>/dev/null; then
  sysctl -w fs.inotify.max_user_instances=1024 2>/dev/null || true
fi

# --- Create venv if it doesn't exist (handles PEP 668) ---
if [[ ! -d "$VENV_DIR" ]]; then
  echo "lucid-solver: creating virtual environment at $VENV_DIR ..."
  python3 -m venv "$VENV_DIR"
  # Upgrade pip inside the venv
  "$VENV_DIR/bin/pip" install --quiet --upgrade pip
fi

# Activate the venv
# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

echo "lucid-solver: installing dependencies (into venv)..."
pip install --no-cache-dir --quiet -r requirements.txt

# Also install proxy deps if the proxy script is present
if [[ -f lucid_proxy.py ]]; then
  pip install --no-cache-dir --quiet httpx prometheus-client diskcache 2>/dev/null || true
fi

echo "lucid-solver: starting uvicorn host=${HOST} port=${PORT} workers=${WORKERS}"
CMD=(python -m uvicorn solver.api:app
  --host "${HOST}"
  --port "${PORT}"
  --workers "${WORKERS}"
  --log-level "${LOG_LEVEL}"
  --no-access-log)

case "${HEADLESS,,}" in
  false|0|no|off)
    if [[ -z "${DISPLAY:-}" ]]; then
      if command -v xvfb-run >/dev/null 2>&1; then
        echo "lucid-solver: HEADLESS=false with no DISPLAY, launching under xvfb-run"
        exec xvfb-run -a -s "-screen 0 1366x768x24 -nolisten tcp" "${CMD[@]}"
      fi
      echo "lucid-solver: HEADLESS=false needs DISPLAY or xvfb-run (install xvfb)" >&2
      exit 1
    fi
    ;;
esac

exec "${CMD[@]}"
