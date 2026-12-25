"""FastAPI application exposing the Turnstile solver as an HTTP service.

Endpoints
---------
``POST /solve``          Solve a Turnstile challenge.
``POST /solve/batch``    Solve many challenges concurrently.
``POST /challenge``      Bypass a Cloudflare managed challenge page.
``POST /workink``        Clear Cloudflare and drive a work.ink link session.
``POST /hsolve``         Solve an hCaptcha challenge.
``GET  /health``         Liveness probe, browser + cache + pool status.
``GET  /stats``          Latency percentiles, success rate, error buckets.
``POST /cache/clear``    Drop cached tokens.
``POST /prewarm``        Ensure the browser pool is up.

Concurrency
-----------
All browser work runs on the asyncio event loop through
:class:`solver.async_engine.AsyncEngine`: one Chrome process with a pool of
pre-warmed browser contexts.  Up to ``POOL_SIZE`` solves run in parallel;
requests beyond that wait in ``asyncio.Queue`` up to ``QUEUE_TIMEOUT``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
import traceback
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, Deque, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

from solver import __version__ as SOLVER_VERSION
from solver.async_engine import AsyncEngine
from solver.page_meta import fetch_page_meta
from solver.proxy import ProxyManager
from solver.web import HOMEPAGE_HTML

# ---------------------------------------------------------------------------
# JSON logging to stdout
# ---------------------------------------------------------------------------

_LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()


class JsonFormatter(logging.Formatter):
    """Emit every log record as a single-line JSON object."""

    _SYS_ATTRS = (
        "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
        "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
        "created", "msecs", "relativeCreated", "thread", "threadName",
        "processName", "process", "message", "asctime", "taskName",
    )

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "ts": round(time.time(), 3),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in self._SYS_ATTRS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def _configure_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(_LOG_LEVEL)
    for noisy in ("urllib3", "patchright", "playwright", "asyncio", "watchfiles"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


_configure_logging()
logger = logging.getLogger("solver.api")


# ---------------------------------------------------------------------------
# Metrics store
# ---------------------------------------------------------------------------

class _Metrics:
    """In-process metrics counter, thread-safe."""

    def __init__(self, history: int = 500) -> None:
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._solves_total = 0
        self._solves_success = 0
        self._solves_failed = 0
        self._latencies_ms: Deque[int] = deque(maxlen=history)
        self._errors: Dict[str, int] = {}
        self._widget_types: Dict[str, int] = {}
        self._last_solve: Optional[Dict[str, Any]] = None

    def record(self, result: Dict[str, Any]) -> None:
        with self._lock:
            self._solves_total += 1
            elapsed = int(result.get("elapsed_ms", 0))
            # Cached answers cost 0ms; keep them out of the latency window
            # so avg/p95 describe real solves.
            if not result.get("cached"):
                self._latencies_ms.append(elapsed)
            status = result.get("status")
            wt = result.get("widget_type", "managed")
            self._widget_types[wt] = self._widget_types.get(wt, 0) + 1
            if status == "success":
                self._solves_success += 1
            else:
                self._solves_failed += 1
                err = result.get("error") or "unknown"
                code = result.get("error_code")
                if code:
                    bucket = str(code)
                else:
                    bucket = err.split(":", 1)[0].strip() or "unknown"
                self._errors[bucket] = self._errors.get(bucket, 0) + 1
            self._last_solve = {
                "status": status,
                "elapsed_ms": elapsed,
                "attempts": result.get("attempts"),
                "widget_type": wt,
                "cached": bool(result.get("cached")),
                "solver": result.get("solver"),
                "error_code": result.get("error_code"),
                "error": result.get("error"),
                "ts": round(time.time(), 3),
            }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            total = self._solves_total
            success = self._solves_success
            failed = self._solves_failed
            latencies = sorted(self._latencies_ms)
            avg_ms = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
            p50 = _pct(latencies, 0.50)
            p95 = _pct(latencies, 0.95)
            success_rate = round((success / total) * 100, 2) if total else 0.0
            return {
                "uptime_s": round(time.time() - self._started_at, 2),
                "solves_total": total,
                "solves_success": success,
                "solves_failed": failed,
                "success_rate_pct": success_rate,
                "avg_ms": avg_ms,
                "p50_ms": p50,
                "p95_ms": p95,
                "errors": dict(self._errors),
                "widget_types": dict(self._widget_types),
                "last_solve": self._last_solve,
            }


def _pct(sorted_values: list, q: float) -> float:
    if not sorted_values:
        return 0.0
    idx = min(len(sorted_values) - 1, int(round((len(sorted_values) - 1) * q)))
    return float(round(sorted_values[idx], 2))


metrics = _Metrics()
proxy_manager = ProxyManager()
engine = AsyncEngine()

_POOL_PROXY_AUTO = os.getenv("PROXY_POOL_AUTO", "false").strip().lower() in (
    "1", "true", "yes", "on",
)
_PROXY_NET_HINTS = (
    "err_proxy", "err_tunnel", "err_socks", "err_connection",
    "err_timed_out", "err_name_not_resolved", "err_address_unreachable",
    "proxy_connection_failed", "proxy_error", "goto_timeout",
)


def _choose_proxy(explicit: Optional[str], use_pool: bool) -> Optional[str]:
    """Return explicit proxy or O(1) round-robin pick from the warm pool."""
    if explicit:
        return explicit
    if not use_pool and not _POOL_PROXY_AUTO:
        return None
    proxy = proxy_manager.rotate()
    if proxy is None and use_pool:
        logger.warning("pool_proxy_requested_but_empty")
    return proxy


async def _fill_page_meta(
    url: str, proxy: Optional[str], action: Optional[str],
    cdata: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """Refresh Turnstile action/cdata from the page's live attributes.

    Sites that generate a fresh ``data-cdata`` on every GET invalidate any
    value scraped earlier, so a token rendered with the caller's cached value
    is rejected by the site's verify endpoint even though Cloudflare issued
    it.  The live page values therefore win for any attribute present; values
    supplied by the caller remain the fallback when the page cannot be read
    or does not declare that attribute.
    """
    meta = await fetch_page_meta(url, proxy)
    if meta.get("action") is not None:
        action = meta["action"]
    if meta.get("cdata") is not None:
        cdata = meta["cdata"]
    return action, cdata


def _note_proxy_result(proxy: Optional[str], result: Dict[str, Any]) -> None:
    if not proxy:
        return
    ok = result.get("status") == "success" or bool(result.get("ok"))
    if ok:
        proxy_manager.report_success(proxy)
        return
    code = str(result.get("error_code") or "")
    err = str(result.get("error") or result.get("detail") or "")
    haystack = f"{code} {err}".lower()
    if any(hint in haystack for hint in _PROXY_NET_HINTS):
        proxy_manager.report_failure(proxy, code or err[:80])


# ---------------------------------------------------------------------------
# Auth dependency
# ---------------------------------------------------------------------------

_API_KEY = os.getenv("API_KEY", "").strip() or None


def _verify_api_key(x_api_key: Optional[str] = Header(default=None)) -> None:
    if _API_KEY is None:
        return
    if not x_api_key or x_api_key != _API_KEY:
        raise HTTPException(status_code=401, detail="invalid or missing X-API-Key")


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

_WIDGET_TYPES = ("managed", "non-interactive", "invisible")
_THEMES = ("auto", "light", "dark")
_SIZES = ("normal", "flexible", "compact")
_APPEARANCES = ("always", "execute", "interaction-only")
_EXECUTIONS = ("render", "execute")


class SolveRequest(BaseModel):
    url: str = Field(..., description="Target URL registered with the sitekey.")
    sitekey: str = Field(..., description="Cloudflare Turnstile sitekey (0x...).")
    proxy: Optional[str] = Field(None, description="Per-request proxy override.")
    widget_type: str = Field("managed", description="managed | non-interactive | invisible")
    action: Optional[str] = Field(None, description="Turnstile action embedded in token.")
    cdata: Optional[str] = Field(None, description="Custom data echoed back by siteverify.")
    theme: str = Field("auto", description="auto | light | dark")
    size: str = Field("normal", description="normal | flexible | compact")
    language: str = Field("auto", description="auto or ISO 639-1 code.")
    appearance: Optional[str] = Field(None, description="Override: always | execute | interaction-only")
    execution: Optional[str] = Field(None, description="Override: render | execute")
    use_pool_proxy: bool = Field(False, description="Rotate a proxy from PROXY_LIST when proxy is unset.")

    @field_validator("widget_type")
    @classmethod
    def _v_widget(cls, v: str) -> str:
        v = (v or "managed").strip().lower()
        if v not in _WIDGET_TYPES:
            raise ValueError(f"widget_type must be one of {_WIDGET_TYPES}")
        return v

    @field_validator("theme")
    @classmethod
    def _v_theme(cls, v: str) -> str:
        v = (v or "auto").strip().lower()
        if v not in _THEMES:
            raise ValueError(f"theme must be one of {_THEMES}")
        return v

    @field_validator("size")
    @classmethod
    def _v_size(cls, v: str) -> str:
        v = (v or "normal").strip().lower()
        if v not in _SIZES:
            raise ValueError(f"size must be one of {_SIZES}")
        return v

    @field_validator("appearance")
    @classmethod
    def _v_appearance(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip().lower()
        if v not in _APPEARANCES:
            raise ValueError(f"appearance must be one of {_APPEARANCES}")
        return v

    @field_validator("execution")
    @classmethod
    def _v_execution(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip().lower()
        if v not in _EXECUTIONS:
            raise ValueError(f"execution must be one of {_EXECUTIONS}")
        return v

    @field_validator("sitekey")
    @classmethod
    def _v_sitekey(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("sitekey is required")
        return v

    @field_validator("url")
    @classmethod
    def _v_url(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("url is required")
        if not v.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        return v


class SolveResponse(BaseModel):
    token: Optional[str]
    elapsed_ms: int
    useragent: Optional[str]
    status: str
    attempts: int
    widget_type: str
    proxy_used: Optional[str] = None
    error: Optional[str] = None
    error_code: Optional[str] = None
    stack: Optional[str] = None
    cached: Optional[bool] = None
    solver: Optional[str] = None


class HealthResponse(BaseModel):
    status: str
    uptime: float
    solves_total: int
    auth_enabled: bool


class StatsResponse(BaseModel):
    success_rate_pct: float
    avg_ms: float
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    solves_total: int
    solves_success: int
    solves_failed: int
    errors: Dict[str, int]
    widget_types: Dict[str, int]
    uptime_s: float
    active_solves: int = 0
    pool_size: int = 0
    last_solve: Optional[Dict[str, Any]] = None


class ChallengeRequest(BaseModel):
    url: str = Field(..., description="Target URL behind a Cloudflare managed challenge.")
    proxy: Optional[str] = Field(None, description="Per-request proxy override.")
    timeout: Optional[int] = Field(30, description="Challenge timeout in seconds.")
    use_pool_proxy: bool = Field(False, description="Rotate a proxy from PROXY_LIST when proxy is unset.")


class WorkInkRequest(BaseModel):
    url: str = Field(..., description="work.ink link URL (https://work.ink/<id>/<slug>).")
    proxy: Optional[str] = Field(None, description="Per-request sticky proxy override.")
    timeout: Optional[int] = Field(90, description="Total challenge + unlock timeout in seconds.")
    use_pool_proxy: bool = Field(False, description="Rotate a proxy from PROXY_LIST when proxy is unset.")
    customerToken: Optional[str] = Field(
        None,
        description="Optional Work.ink customer session token (localStorage.customerToken).",
    )

    @field_validator("url")
    @classmethod
    def _v_url(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("url is required")
        if not v.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        return v


class BatchTask(BaseModel):
    url: str
    sitekey: str
    widget_type: str = "managed"
    proxy: Optional[str] = None
    action: Optional[str] = None
    cdata: Optional[str] = None
    theme: str = "auto"
    size: str = "normal"
    language: str = "auto"


class BatchSolveRequest(BaseModel):
    tasks: list[BatchTask] = Field(..., description="List of {url, sitekey, widget_type} objects.")


class HSolveRequest(BaseModel):
    url: str = Field(..., description="Target URL registered with the hCaptcha sitekey.")
    sitekey: str = Field(..., description="hCaptcha sitekey (UUID format).")
    proxy: Optional[str] = Field(None, description="Per-request proxy override ('auto' for SOCKS5).")
    theme: str = Field("light", description="Widget theme: light or dark.")
    size: str = Field("normal", description="Widget size: normal, compact, or invisible.")


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _lifespan(app: FastAPI):
    proxy_manager.start()
    await engine.start()
    logger.info(
        "api_started",
        extra={
            "cfsolve_enabled": engine.cfsolve_enabled,
            "auth_enabled": _API_KEY is not None,
            "proxy_pool_size": len(proxy_manager),
            "proxy_pool_auto": _POOL_PROXY_AUTO,
            "log_level": _LOG_LEVEL,
            "headless": os.getenv("HEADLESS", "true").lower() in ("1", "true", "yes", "on"),
            "display": os.getenv("DISPLAY", ""),
            "max_retries": int(os.getenv("MAX_RETRIES", "2")),
            "solve_timeout": int(os.getenv("SOLVE_TIMEOUT", "20")),
            "browser_type": os.getenv("BROWSER_TYPE", "chrome"),
            "pool_size": engine.pool_size,
            "version": SOLVER_VERSION,
        },
    )
    try:
        yield
    finally:
        proxy_manager.stop()
        await engine.stop()


def create_app() -> FastAPI:
    app = FastAPI(
        title="Lucid Turnstile Solver",
        version=SOLVER_VERSION,
        description="Cloudflare Turnstile token solver API (patchright-based, all widget types).",
        docs_url="/docs",
        redoc_url=None,
        lifespan=_lifespan,
    )

    @app.middleware("http")
    async def _access_log(request: Request, call_next):
        started = time.monotonic()
        response: JSONResponse = await call_next(request)
        dur_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "http_request",
            extra={
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "dur_ms": dur_ms,
                "client": request.client.host if request.client else None,
                "client_ip": (
                    request.headers.get("cf-connecting-ip")
                    or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
                    or (request.client.host if request.client else None)
                ),
                "ua": (request.headers.get("user-agent") or "")[:90],
            },
        )
        return response

    @app.get("/health", tags=["meta"])
    async def health():
        """Comprehensive health check — browser, cache, proxy, pool status."""
        snap = metrics.snapshot()
        return {
            "status": "ok",
            "uptime": round(snap["uptime_s"], 2),
            "solves_total": snap["solves_total"],
            "auth_enabled": _API_KEY is not None,
            "browser_alive": engine.browser_alive,
            "headless": engine.headless,
            "display": os.getenv("DISPLAY", ""),
            "cache": engine.cache_stats,
            "pool": engine.pool_stats,
            "proxies": proxy_manager.stats(),
        }

    @app.get("/stats", response_model=StatsResponse, tags=["meta"])
    async def stats(_: None = Depends(_verify_api_key)) -> StatsResponse:
        snap = metrics.snapshot()
        pool = engine.pool_stats
        return StatsResponse(
            success_rate_pct=snap["success_rate_pct"],
            avg_ms=snap["avg_ms"],
            p50_ms=snap["p50_ms"],
            p95_ms=snap["p95_ms"],
            solves_total=snap["solves_total"],
            solves_success=snap["solves_success"],
            solves_failed=snap["solves_failed"],
            errors=snap["errors"],
            widget_types=snap["widget_types"],
            uptime_s=snap["uptime_s"],
            active_solves=pool["active"],
            pool_size=pool["size"],
            last_solve=snap["last_solve"],
        )

    @app.post(
        "/solve",
        response_model=SolveResponse,
        tags=["solver"],
        dependencies=[Depends(_verify_api_key)],
    )
    async def solve(req: SolveRequest) -> JSONResponse:
        proxy = _choose_proxy(req.proxy, req.use_pool_proxy)
        action, cdata = await _fill_page_meta(
            req.url, proxy, req.action, req.cdata,
        )

        logger.info(
            "solve_request",
            extra={
                "url": req.url,
                "sitekey": req.sitekey[:10] + "...",
                "widget_type": req.widget_type,
                "theme": req.theme,
                "size": req.size,
                "proxy": bool(proxy),
                "has_action": action is not None,
                "has_cdata": cdata is not None,
            },
        )

        try:
            result = await engine.solve(
                url=req.url,
                sitekey=req.sitekey,
                proxy=proxy,
                widget_type=req.widget_type,
                action=action,
                cdata=cdata,
                theme=req.theme,
                size=req.size,
                language=req.language,
                appearance=req.appearance,
                execution=req.execution,
            )
        except Exception as exc:
            stack = traceback.format_exc()
            logger.error(
                "solve_crash error=%s stack=%s",
                f"{type(exc).__name__}: {exc}"[:200], stack[-1200:],
                extra={"stack": stack[-4000:]},
            )
            payload = SolveResponse(
                token=None,
                elapsed_ms=0,
                useragent=None,
                status="failed",
                attempts=0,
                widget_type=req.widget_type,
                error=f"{type(exc).__name__}: {exc}",
                error_code="internal_error",
                stack=stack[-4000:],
                solver="browser",
            ).model_dump()
            metrics.record(payload)
            return JSONResponse(status_code=500, content=payload)
        _note_proxy_result(proxy, result)
        metrics.record(result)

        status = result.get("status", "failed")
        if status != "success":
            code = str(result.get("error_code") or "")
            http_status = {
                "queue_full": 429,
                "queue_timeout": 503,
                "solve_timeout": 504,
            }.get(code, 502)
            return JSONResponse(
                status_code=http_status,
                content=SolveResponse(**result).model_dump(),
            )
        return JSONResponse(status_code=200, content=SolveResponse(**result).model_dump())

    @app.post("/challenge", tags=["solver"], dependencies=[Depends(_verify_api_key)])
    async def challenge(req: 'ChallengeRequest') -> JSONResponse:
        """Bypass a Cloudflare managed challenge and return full session material."""
        proxy = _choose_proxy(req.proxy, req.use_pool_proxy)
        result = await engine.challenge(
            url=req.url, proxy=proxy, timeout=req.timeout or 30,
        )
        _note_proxy_result(proxy, result)
        metrics.record(result)
        code = 200 if result.get("ok") else 502
        return JSONResponse(status_code=code, content=result)

    @app.post("/workink", tags=["solver"], dependencies=[Depends(_verify_api_key)])
    async def workink(req: 'WorkInkRequest') -> JSONResponse:
        """Clear Cloudflare then drive work.ink until s_lkds.url lands."""
        proxy = _choose_proxy(req.proxy, req.use_pool_proxy)
        result = await engine.workink(
            url=req.url, proxy=proxy, timeout=req.timeout or 90,
            customer_token=req.customerToken,
        )
        _note_proxy_result(proxy, result)
        metrics.record(result)
        code = 200 if result.get("ok") else 502
        return JSONResponse(status_code=code, content=result)

    @app.post("/hsolve", tags=["solver"], dependencies=[Depends(_verify_api_key)])
    async def hsolve(req: 'HSolveRequest') -> JSONResponse:
        """Solve an hCaptcha challenge."""
        proxy = _choose_proxy(req.proxy, False)
        result = await engine.hsolve(
            url=req.url, sitekey=req.sitekey,
            proxy=proxy, theme=req.theme, size=req.size,
        )
        _note_proxy_result(proxy, result)
        metrics.record(result)
        if result.get("status") == "success":
            return JSONResponse(status_code=200, content=result)
        return JSONResponse(status_code=502, content=result)

    @app.post("/solve/batch", tags=["solver"], dependencies=[Depends(_verify_api_key)])
    async def solve_batch(req: 'BatchSolveRequest') -> JSONResponse:
        """Solve multiple Turnstile challenges concurrently.

        Body: ``{"tasks": [{"url":"...","sitekey":"0x4AAA..."}, ...]}``
        Returns a list of results in the same order. Cache hits return instantly.
        Tasks run in parallel up to POOL_SIZE; extra tasks queue.
        """
        async def _run_one(task: BatchTask) -> Dict[str, Any]:
            proxy = _choose_proxy(task.proxy, False)
            try:
                action, cdata = await _fill_page_meta(
                    task.url, proxy, task.action, task.cdata,
                )
                result = await engine.solve(
                    url=task.url,
                    sitekey=task.sitekey,
                    proxy=proxy,
                    widget_type=task.widget_type,
                    action=action,
                    cdata=cdata,
                    theme=task.theme,
                    size=task.size,
                    language=task.language,
                )
                _note_proxy_result(proxy, result)
                return result
            except Exception as exc:
                stack = traceback.format_exc()
                logger.error(
                    "batch_task_crash error=%s stack=%s",
                    f"{type(exc).__name__}: {exc}"[:200], stack[-1200:],
                )
                return {
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "error_code": "internal_error",
                    "stack": stack[-4000:],
                    "elapsed_ms": 0,
                }

        results = await asyncio.gather(*[_run_one(t) for t in req.tasks])
        for r in results:
            metrics.record(r)
        return JSONResponse(status_code=200, content={"results": list(results)})

    @app.post("/cache/clear", tags=["meta"], dependencies=[Depends(_verify_api_key)])
    async def clear_cache() -> dict:
        """Clear the token cache."""
        engine.clear_cache()
        return {"status": "cleared", "cache": engine.cache_stats}

    @app.post("/prewarm", tags=["meta"], dependencies=[Depends(_verify_api_key)])
    async def prewarm() -> dict:
        """Ensure the browser pool is up and warm."""
        await engine.prewarm()
        return {"status": "prewarmed", "browser_alive": engine.browser_alive}

    @app.get("/", tags=["meta"], response_class=HTMLResponse)
    async def root() -> HTMLResponse:
        return HTMLResponse(content=HOMEPAGE_HTML)

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "solver.api:app",
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
        workers=int(os.getenv("WORKERS", "1")),
        log_config=None,
    )
