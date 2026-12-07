#!/usr/bin/env python3
"""Patch solver/core.py to use a dedicated browser worker thread.

The browser lives in ONE thread. Solve requests are queued to it.
This avoids the greenlet "Cannot switch to a different thread" error.
"""
import sys

core_path = "/opt/lucid-solver/solver/core.py"
with open(core_path) as f:
    src = f.read()

# Check if already patched
if "BrowserWorker" in src:
    print("Already patched")
    sys.exit(0)

# Add the BrowserWorker class and modify get_solver() to use it
patch = '''

# ---------------------------------------------------------------------------
# Browser Worker Thread — runs the browser in a dedicated thread to avoid
# the patchright/greenlet "Cannot switch to a different thread" error on
# Python 3.14. The browser lives in this thread; solve requests are queued.
# ---------------------------------------------------------------------------
import threading
import queue as _queue

class _SolveRequest:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.result = None
        self.error = None
        self.done = threading.Event()

class BrowserWorker:
    """Runs a TurnstileSolver in a dedicated thread. Thread-safe."""
    _instances = []
    _lock = threading.Lock()

    def __init__(self, **solver_kwargs):
        self._solver_kwargs = solver_kwargs
        self._solver = None
        self._queue = _queue.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready = threading.Event()
        # Wait for the solver to initialize
        self._ready.wait(timeout=30)
        with BrowserWorker._lock:
            BrowserWorker._instances.append(self)

    def _run(self):
        """Main loop: create the solver in THIS thread, then process requests."""
        try:
            from solver.browser import BrowserLauncher
            from solver.pool import BrowserPool
            # Create the solver in this thread (greenlet stays here)
            self._solver = TurnstileSolver(**self._solver_kwargs)
            self._ready.set()
        except Exception as e:
            self._solver = None
            self._ready.set()
            import traceback
            print(f"BrowserWorker init failed: {e}", file=sys.stderr)
            traceback.print_exc()
            return

        while True:
            req = self._queue.get()
            if req is None:
                break
            try:
                req.result = self._solver.solve(**req.kwargs)
            except Exception as e:
                req.error = e
            req.done.set()

    def solve(self, **kwargs):
        """Submit a solve request and wait for the result."""
        req = _SolveRequest(**kwargs)
        self._queue.put(req)
        req.done.wait(timeout=120)
        if not req.done.is_set():
            raise TimeoutError("solve timed out after 120s")
        if req.error:
            raise req.error
        return req.result

    @property
    def browser_alive(self):
        if self._solver and hasattr(self._solver, '_browser') and self._solver._browser:
            try:
                return self._solver._browser.is_connected()
            except:
                return False
        return False


# Global worker pool — one worker per POOL_SIZE entry
_workers = []
_worker_index = 0
_worker_lock = threading.Lock()

def _get_worker():
    """Get the next worker (round-robin)."""
    global _worker_index
    with _worker_lock:
        if not _workers:
            return None
        w = _workers[_worker_index % len(_workers)]
        _worker_index += 1
        return w

def _init_workers():
    """Initialize the worker pool."""
    global _workers
    if _workers:
        return
    import os
    pool_size = int(os.getenv("POOL_SIZE", "2"))
    headless = os.getenv("HEADLESS", "true").lower() == "true"
    for i in range(pool_size):
        try:
            w = BrowserWorker(headless=headless,
                            max_retries=int(os.getenv("MAX_RETRIES", "2")),
                            timeout=int(os.getenv("SOLVE_TIMEOUT", "15")),
                            browser_type=os.getenv("BROWSER_TYPE", "chrome"))
            _workers.append(w)
        except Exception as e:
            print(f"Failed to create worker {i}: {e}", file=sys.stderr)

# Patch get_solver to return a worker-based proxy
_original_get_solver = get_solver

class _SolverProxy:
    """Proxy that routes solve calls to worker threads."""
    def solve(self, **kwargs):
        _init_workers()
        w = _get_worker()
        if w is None:
            raise RuntimeError("no browser workers available")
        return w.solve(**kwargs)
    @property
    def browser_alive(self):
        _init_workers()
        return any(w.browser_alive for w in _workers)

_solver_proxy = _SolverProxy()

def get_solver_patched():
    return _solver_proxy

# Replace get_solver
get_solver = get_solver_patched
'''

with open(core_path, 'w') as f:
    f.write(src + patch)

print("BrowserWorker patch applied successfully")
