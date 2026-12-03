from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Coroutine

import asyncpg
import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    before_sleep_log,
)

from app.circuitbreaker import CircuitBreaker
from app.config import settings

logger = logging.getLogger("api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# ── Circuit breakers (one per upstream) ──────────────────────
cb_redis = CircuitBreaker(
    "redis",
    failure_threshold=settings.cb_failure_threshold,
    recovery_timeout=settings.cb_recovery_timeout,
)
cb_postgres = CircuitBreaker(
    "postgres",
    failure_threshold=settings.cb_failure_threshold,
    recovery_timeout=settings.cb_recovery_timeout,
)


# ── Retry-decorated low-level calls ─────────────────────────

@retry(
    retry=retry_if_exception_type((
        ConnectionError, OSError, asyncpg.PostgresConnectionError,
        asyncpg.InterfaceError, asyncpg.InternalClientError,
    )),
    stop=stop_after_attempt(settings.retry_attempts),
    wait=wait_exponential(
        multiplier=1, min=settings.retry_min_wait, max=settings.retry_max_wait,
    ),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
async def _pg_execute(pool: asyncpg.Pool, query: str, *args: Any) -> Any:
    async with asyncio.timeout(settings.pg_command_timeout):
        async with pool.acquire(timeout=settings.pg_connect_timeout) as conn:
            return await conn.execute(query, *args)


@retry(
    retry=retry_if_exception_type((
        ConnectionError, OSError, asyncpg.PostgresConnectionError,
        asyncpg.InterfaceError, asyncpg.InternalClientError,
    )),
    stop=stop_after_attempt(settings.retry_attempts),
    wait=wait_exponential(
        multiplier=1, min=settings.retry_min_wait, max=settings.retry_max_wait,
    ),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
async def _pg_fetchval(pool: asyncpg.Pool, query: str, *args: Any) -> Any:
    async with asyncio.timeout(settings.pg_command_timeout):
        async with pool.acquire(timeout=settings.pg_connect_timeout) as conn:
            return await conn.fetchval(query, *args)


@retry(
    retry=retry_if_exception_type((
        ConnectionError, OSError,
        aioredis.ConnectionError, aioredis.TimeoutError,
    )),
    stop=stop_after_attempt(settings.retry_attempts),
    wait=wait_exponential(
        multiplier=1, min=settings.retry_min_wait, max=settings.retry_max_wait,
    ),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
async def _redis_call(redis_client: aioredis.Redis, method: str, *args: Any) -> Any:
    async with asyncio.timeout(settings.redis_socket_timeout):
        return await getattr(redis_client, method)(*args)


# ── Helper: call through circuit breaker ─────────────────────

async def _with_cb(
    cb: CircuitBreaker,
    coro_fn: Callable[..., Coroutine[Any, Any, Any]],
    *args: Any,
    service_name: str = "",
) -> Any:
    if not cb.is_call_allowed():
        raise HTTPException(
            status_code=503,
            detail=f"{service_name} circuit breaker OPEN — fast-failing",
        )
    try:
        result = await coro_fn(*args)
        await cb.record_success()
        return result
    except HTTPException:
        raise
    except Exception as exc:
        await cb.record_failure()
        raise exc


# ── Lifespan ─────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # ── startup ──
    app.state.redis = aioredis.Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        decode_responses=True,
        socket_connect_timeout=settings.redis_socket_connect_timeout,
        socket_timeout=settings.redis_socket_timeout,
        retry_on_timeout=settings.redis_retry_on_timeout,
    )
    app.state.pg_pool = await asyncpg.create_pool(
        dsn=settings.dsn,
        min_size=settings.pg_pool_min,
        max_size=settings.pg_pool_max,
        command_timeout=settings.pg_command_timeout,
    )
    async with app.state.pg_pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kv (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
    logger.info(
        "startup complete — redis=%s:%s  pg=%s:%s  pool=[%d..%d]  "
        "retry=%dx  cb_threshold=%d  cb_recovery=%.0fs",
        settings.redis_host, settings.redis_port,
        settings.db_host, settings.db_port,
        settings.pg_pool_min, settings.pg_pool_max,
        settings.retry_attempts, settings.cb_failure_threshold,
        settings.cb_recovery_timeout,
    )
    yield
    # ── shutdown ──
    await app.state.redis.aclose()
    await app.state.pg_pool.close()


app = FastAPI(
    title="StackTester API",
    description="Local application used for StackTester resilience experiments.",
    lifespan=lifespan,
)


# ── Health ───────────────────────────────────────────────────
@app.get("/health")
async def health():
    checks: dict[str, Any] = {}
    try:
        await app.state.redis.ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = f"error: {exc}"
    try:
        async with app.state.pg_pool.acquire(timeout=2) as conn:
            await conn.fetchval("SELECT 1")
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"error: {exc}"

    checks["cb_redis"] = cb_redis.status()
    checks["cb_postgres"] = cb_postgres.status()

    healthy = checks.get("redis") == "ok" and checks.get("postgres") == "ok"
    return {"status": "healthy" if healthy else "degraded", "checks": checks}


# ── Key-Value via Redis ──────────────────────────────────────
@app.put("/kv/{key}")
async def put_kv(key: str, value: str):
    t0 = time.monotonic()
    try:
        await _with_cb(
            cb_redis,
            _redis_call, app.state.redis, "set", key, value,
            service_name="redis",
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("redis SET failed after retries: %s", exc)
        raise HTTPException(status_code=503, detail=f"redis unavailable: {exc}")
    latency_ms = (time.monotonic() - t0) * 1000
    return {"key": key, "stored": "redis", "latency_ms": round(latency_ms, 2)}


@app.get("/kv/{key}")
async def get_kv(key: str):
    t0 = time.monotonic()
    try:
        value = await _with_cb(
            cb_redis,
            _redis_call, app.state.redis, "get", key,
            service_name="redis",
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("redis GET failed after retries: %s", exc)
        raise HTTPException(status_code=503, detail=f"redis unavailable: {exc}")
    latency_ms = (time.monotonic() - t0) * 1000
    if value is None:
        raise HTTPException(status_code=404, detail="key not found")
    return {"key": key, "value": value, "latency_ms": round(latency_ms, 2)}


# ── Key-Value via PostgreSQL ─────────────────────────────────
@app.put("/db/{key}")
async def put_db(key: str, value: str):
    t0 = time.monotonic()
    try:
        await _with_cb(
            cb_postgres,
            _pg_execute, app.state.pg_pool,
            "INSERT INTO kv (key, value) VALUES ($1, $2) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            key, value,
            service_name="postgres",
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("pg INSERT failed after retries: %s", exc)
        raise HTTPException(status_code=503, detail=f"postgres unavailable: {exc}")
    latency_ms = (time.monotonic() - t0) * 1000
    return {"key": key, "stored": "postgres", "latency_ms": round(latency_ms, 2)}


@app.get("/db/{key}")
async def get_db(key: str):
    t0 = time.monotonic()
    try:
        row = await _with_cb(
            cb_postgres,
            _pg_fetchval, app.state.pg_pool,
            "SELECT value FROM kv WHERE key = $1", key,
            service_name="postgres",
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("pg SELECT failed after retries: %s", exc)
        raise HTTPException(status_code=503, detail=f"postgres unavailable: {exc}")
    latency_ms = (time.monotonic() - t0) * 1000
    if row is None:
        raise HTTPException(status_code=404, detail="key not found")
    return {"key": key, "value": row, "latency_ms": round(latency_ms, 2)}
