"""Async browser pool for concurrent solve handling.

Uses ``asyncio.Queue`` (not ``queue.Queue``) so that ``acquire()`` yields
to the event loop while waiting for an available browser.  This prevents
the deadlock where a queued request blocks the event loop and prevents
in-progress solves from completing.

v2: MULTI-CONTEXT mode — one Chrome process with N browser contexts
instead of N separate Chrome processes. This is 5x more memory-efficient:
  - Old: POOL_SIZE=10 → 10 Chrome processes × 180MB = 1.8GB
  - New: POOL_SIZE=10 → 1 Chrome process + 10 contexts = ~380MB
  - Same concurrency, 5x less RAM → more solves per GB

Enable via env: MULTI_CONTEXT=1 (default on for POOL_SIZE > 2)
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

from solver.browser import BrowserLauncher

logger = logging.getLogger("solver.pool")

_MULTI_CONTEXT = os.getenv("MULTI_CONTEXT", "1") == "1"  # default on


class BrowserPool:
    def __init__(
        self,
        size: int = 2,
        queue_timeout: int = 60,
        **launcher_kwargs,
    ) -> None:
        self._size = size
        self._queue_timeout = queue_timeout
        self._available: asyncio.Queue[int] = asyncio.Queue()
        self._launchers: list[BrowserLauncher] = []
        self._initialized = False
        self._multi_context = _MULTI_CONTEXT and size > 2

        if self._multi_context:
            # MULTI-CONTEXT: one Chrome process, N contexts
            # Each "launcher" shares the same browser but has its own context
            self._shared_launcher = BrowserLauncher(**launcher_kwargs)
            self._launchers = [self._shared_launcher]  # single Chrome process
            logger.info("browser_pool_created MULTI-CONTEXT mode: 1 Chrome process, %d contexts, queue_timeout=%ds (saves ~%dMB RAM)",
                        size, queue_timeout, (size - 1) * 160)
        else:
            # LEGACY: N separate Chrome processes
            self._shared_launcher = None
            for i in range(size):
                self._launchers.append(BrowserLauncher(**launcher_kwargs))
            logger.info("browser_pool_created LEGACY mode: %d Chrome processes, queue_timeout=%ds", size, queue_timeout)

        for i in range(size):
            self._available.put_nowait(i)

    async def acquire(self) -> tuple[int, BrowserLauncher]:
        """Acquire an available browser. Yields to event loop while waiting."""
        try:
            idx = await asyncio.wait_for(
                self._available.get(), timeout=self._queue_timeout
            )
        except asyncio.TimeoutError:
            raise TimeoutError(
                f"no browser available within {self._queue_timeout}s "
                f"(pool_size={self._size})"
            )
        if self._multi_context:
            launcher = self._shared_launcher
        else:
            launcher = self._launchers[idx]
        logger.debug("pool_acquire idx=%d", idx)
        return idx, launcher

    def release(self, idx: int) -> None:
        """Return a browser to the pool (non-blocking)."""
        self._available.put_nowait(idx)
        logger.debug("pool_release idx=%d", idx)

    @property
    def size(self) -> int:
        return self._size

    @property
    def available_count(self) -> int:
        return self._available.qsize()

    @property
    def busy_count(self) -> int:
        return self._size - self._available.qsize()

    @property
    def multi_context(self) -> bool:
        return self._multi_context

    async def stop(self) -> None:
        if self._multi_context:
            try:
                await self._shared_launcher.stop()
            except Exception:
                pass
        else:
            for launcher in self._launchers:
                try:
                    await launcher.stop()
                except Exception:
                    pass
        logger.info("browser_pool_stopped")

    def __repr__(self) -> str:
        mode = "multi-context" if self._multi_context else "legacy"
        return f"<BrowserPool mode={mode} size={self._size} available={self.available_count} busy={self.busy_count}>"
