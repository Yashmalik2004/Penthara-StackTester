#!/usr/bin/env python3
"""
Demo: spin up the ensemble with `docker compose up -d`, then run this script.

    pip install httpx
    python demo.py

It exercises the API while injecting various faults through toxiproxy.
"""
from __future__ import annotations

import logging
import time

import httpx

from stacktester.client import ToxiproxyClient
from stacktester.scenarios import FailureScenarios, ProxyTarget

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("demo")

API = "http://localhost:8081"


def api_health() -> dict:
    try:
        r = httpx.get(f"{API}/health", timeout=5)
        return r.json()
    except Exception as exc:
        return {"status": "unreachable", "error": str(exc)}


def api_put_kv(key: str, value: str) -> dict:
    try:
        r = httpx.put(f"{API}/kv/{key}", params={"value": value}, timeout=5)
        return r.json()
    except Exception as exc:
        return {"error": str(exc)}


def api_get_kv(key: str) -> dict:
    try:
        r = httpx.get(f"{API}/kv/{key}", timeout=5)
        return r.json()
    except Exception as exc:
        return {"error": str(exc)}


def api_put_db(key: str, value: str) -> dict:
    try:
        r = httpx.put(f"{API}/db/{key}", params={"value": value}, timeout=5)
        return r.json()
    except Exception as exc:
        return {"error": str(exc)}


def api_get_db(key: str) -> dict:
    try:
        r = httpx.get(f"{API}/db/{key}", timeout=5)
        return r.json()
    except Exception as exc:
        return {"error": str(exc)}


def section(title: str) -> None:
    log.info("=" * 60)
    log.info("  %s", title)
    log.info("=" * 60)


def main() -> None:
    redis_client = ToxiproxyClient("http://localhost:8474")
    db_client = ToxiproxyClient("http://localhost:8475")

    scenarios = FailureScenarios(
        targets={
            "redis": ProxyTarget(client=redis_client, proxy_name="redis"),
            "db": ProxyTarget(client=db_client, proxy_name="postgres"),
        }
    )

    # ── 0. Baseline ─────────────────────────────────────────
    section("Baseline — everything healthy")
    scenarios.reset_all()
    log.info("health: %s", api_health())
    log.info("put redis: %s", api_put_kv("hello", "world"))
    log.info("get redis: %s", api_get_kv("hello"))
    log.info("put db:    %s", api_put_db("hello", "world"))
    log.info("get db:    %s", api_get_db("hello"))

    # ── 1. Redis latency ────────────────────────────────────
    section("Scenario 1 — Redis latency +500ms")
    scenarios.add_latency("redis", latency_ms=500, jitter_ms=100)
    log.info("get redis (slow): %s", api_get_kv("hello"))
    scenarios.remove_latency("redis")
    log.info("get redis (fast): %s", api_get_kv("hello"))

    # ── 2. PostgreSQL partition ──────────────────────────────
    section("Scenario 2 — PostgreSQL full partition")
    scenarios.partition("db")
    log.info("get db (partitioned): %s", api_get_db("hello"))
    log.info("health: %s", api_health())
    scenarios.heal_partition("db")
    time.sleep(1)
    log.info("get db (healed): %s", api_get_db("hello"))

    # ── 3. Redis bandwidth throttle ─────────────────────────
    section("Scenario 3 — Redis bandwidth 1 KB/s")
    scenarios.add_bandwidth_limit("redis", rate_kb=1)
    log.info("get redis (throttled): %s", api_get_kv("hello"))
    scenarios.remove_bandwidth_limit("redis")

    # ── 4. Flaky DB connection ───────────────────────────────
    section("Scenario 4 — Flaky DB (3s outage)")
    scenarios.flaky_connection("db", down_seconds=3.0)
    log.info("get db (after flaky): %s", api_get_db("hello"))

    # ── 5. Simultaneous faults ───────────────────────────────
    section("Scenario 5 — Both Redis + DB degraded")
    scenarios.add_latency("redis", latency_ms=800)
    scenarios.add_latency("db", latency_ms=800)
    log.info("health: %s", api_health())
    log.info("get redis: %s", api_get_kv("hello"))
    log.info("get db:    %s", api_get_db("hello"))

    # ── Cleanup ──────────────────────────────────────────────
    section("Cleanup — reset all toxics")
    scenarios.reset_all()
    log.info("health: %s", api_health())
    log.info("Done.")

    redis_client.close()
    db_client.close()


if __name__ == "__main__":
    main()
