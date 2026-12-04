"""Infrastructure observation: Docker container state and application health.

The two signals are kept separate on purpose:

* ``container`` comes only from ``docker compose ps`` (fixed arguments, run in
  the project directory). If Docker is unavailable it is reported as unknown —
  never inferred from an HTTP check.
* ``application`` comes from real HTTP checks: the demo API's ``/health``
  endpoint (which reports Redis/PostgreSQL connectivity as seen by the app) and
  the Toxiproxy control APIs.
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import time
from typing import Any

import httpx

from stacktester.server.config import Settings

# Components the stack is known to contain, mapped to their compose service.
KNOWN_COMPONENTS: list[dict[str, str]] = [
    {"id": "api", "name": "FastAPI application", "service": "api", "kind": "application"},
    {"id": "redis", "name": "Redis", "service": "redis", "kind": "datastore"},
    {"id": "postgres", "name": "PostgreSQL", "service": "postgres", "kind": "datastore"},
    {"id": "toxiproxy-redis", "name": "Toxiproxy (Redis)", "service": "toxiproxy-redis", "kind": "proxy"},
    {"id": "toxiproxy-db", "name": "Toxiproxy (PostgreSQL)", "service": "toxiproxy-db", "kind": "proxy"},
]
_TOXIPROXY_TARGET = {"toxiproxy-redis": "redis", "toxiproxy-db": "postgres"}
DOCKER_TIMEOUT_SECONDS = 8.0
HTTP_TIMEOUT_SECONDS = 2.5


# ── Docker ───────────────────────────────────────────────────

def _parse_compose_ps(stdout: str) -> list[dict[str, Any]]:
    text = stdout.strip()
    if not text:
        return []
    if text.startswith("["):  # older Compose: one JSON array
        data = json.loads(text)
        return [d for d in data if isinstance(d, dict)]
    rows = []
    for line in text.splitlines():  # newer Compose: one JSON object per line
        line = line.strip()
        if line.startswith("{"):
            rows.append(json.loads(line))
    return rows


def docker_status(settings: Settings) -> dict[str, Any]:
    """Run ``docker compose ps`` with fixed arguments. Never raises."""
    cmd = ["docker", "compose"]
    if settings.compose_project and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", settings.compose_project):
        cmd += ["-p", settings.compose_project]
    cmd += ["ps", "--all", "--format", "json"]
    try:
        proc = subprocess.run(
            cmd, cwd=settings.project_root, capture_output=True, text=True,
            timeout=DOCKER_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        return {"available": False, "reason": "Docker CLI not found on PATH.", "services": {}}
    except subprocess.TimeoutExpired:
        return {"available": False, "reason": "docker compose ps timed out.", "services": {}}
    except OSError as exc:
        return {"available": False, "reason": f"Could not run Docker: {exc}", "services": {}}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        reason = detail[-1] if detail else f"exit code {proc.returncode}"
        return {"available": False, "reason": f"docker compose ps failed: {reason}", "services": {}}
    try:
        rows = _parse_compose_ps(proc.stdout)
    except ValueError as exc:
        return {"available": False, "reason": f"Unreadable docker output: {exc}", "services": {}}

    services: dict[str, Any] = {}
    for row in rows:
        name = row.get("Service") or row.get("Name")
        if not name:
            continue
        ports = []
        for pub in row.get("Publishers") or []:
            if isinstance(pub, dict) and pub.get("PublishedPort"):
                ports.append(f"{pub['PublishedPort']}:{pub.get('TargetPort')}/{pub.get('Protocol', 'tcp')}")
        services[name] = {
            "container_name": row.get("Name"),
            "state": row.get("State") or "unknown",
            "health": row.get("Health") or None,
            "status_text": row.get("Status") or "",
            "published_ports": sorted(set(ports)),
        }
    return {"available": True, "reason": None, "services": services}


# ── HTTP checks ──────────────────────────────────────────────

async def _get(client: httpx.AsyncClient, url: str) -> tuple[httpx.Response | None, float, str | None]:
    t0 = time.perf_counter()
    try:
        resp = await client.get(url)
        return resp, round((time.perf_counter() - t0) * 1000, 2), None
    except httpx.TimeoutException:
        return None, round((time.perf_counter() - t0) * 1000, 2), "timeout"
    except httpx.HTTPError as exc:
        return None, round((time.perf_counter() - t0) * 1000, 2), type(exc).__name__


async def check_api(client: httpx.AsyncClient, settings: Settings) -> dict[str, Any]:
    resp, ms, err = await _get(client, settings.healthcheck_url)
    out: dict[str, Any] = {"url": settings.healthcheck_url, "latency_ms": ms}
    if resp is None:
        return {**out, "status": "unreachable", "detail": err, "body": None}
    try:
        body = resp.json()
    except ValueError:
        return {**out, "status": "unreachable", "detail": f"HTTP {resp.status_code}, non-JSON body", "body": None}
    status = body.get("status") if isinstance(body, dict) else None
    return {
        **out,
        "status": "healthy" if status == "healthy" else "degraded",
        "detail": f"HTTP {resp.status_code}, status={status!r}",
        "body": body,
    }


async def check_toxiproxy(client: httpx.AsyncClient, base_url: str) -> dict[str, Any]:
    resp, ms, err = await _get(client, f"{base_url.rstrip('/')}/proxies")
    out: dict[str, Any] = {"url": base_url, "latency_ms": ms}
    if resp is None or resp.status_code != 200:
        detail = err or (f"HTTP {resp.status_code}" if resp is not None else "no response")
        return {**out, "status": "unreachable", "detail": detail, "proxies": []}
    try:
        data = resp.json()
    except ValueError:
        return {**out, "status": "unreachable", "detail": "non-JSON body", "proxies": []}
    proxies = []
    for name, p in (data or {}).items():
        if not isinstance(p, dict):
            continue
        proxies.append({
            "name": name,
            "enabled": bool(p.get("enabled")),
            "listen": p.get("listen"),
            "upstream": p.get("upstream"),
            "toxics": [
                {"name": t.get("name"), "type": t.get("type"), "attributes": t.get("attributes")}
                for t in p.get("toxics") or [] if isinstance(t, dict)
            ],
        })
    disabled = [p["name"] for p in proxies if not p["enabled"]]
    active = sum(len(p["toxics"]) for p in proxies)
    status = "degraded" if disabled or active else "healthy"
    parts = [f"{len(proxies)} proxy(ies)"]
    if active:
        parts.append(f"{active} active toxic(s)")
    if disabled:
        parts.append(f"disabled: {', '.join(disabled)}")
    return {**out, "status": status, "detail": ", ".join(parts), "proxies": proxies}


# ── Snapshot ─────────────────────────────────────────────────

def _container_view(docker: dict[str, Any], service: str) -> dict[str, Any]:
    if not docker["available"]:
        return {"available": False, "state": "unknown", "health": None,
                "status_text": "", "reason": docker["reason"], "published_ports": []}
    svc = docker["services"].get(service)
    if svc is None:
        return {"available": True, "state": "not_created", "health": None,
                "status_text": "No container for this service", "reason": None, "published_ports": []}
    return {"available": True, "reason": None, **svc}


def _app_view_for_datastore(api: dict[str, Any], key: str) -> dict[str, Any]:
    source = "FastAPI /health (connectivity as seen by the application)"
    body = api.get("body")
    if not isinstance(body, dict):
        return {"status": "unknown", "source": source,
                "detail": "API health endpoint unreachable; dependency health unknown."}
    check = (body.get("checks") or {}).get(key)
    cb = (body.get("checks") or {}).get(f"cb_{key}")
    if check == "ok":
        status, detail = "healthy", "ok"
    elif check is None:
        status, detail = "unknown", "no check reported"
    else:
        status, detail = "down", str(check)
    return {"status": status, "source": source, "detail": detail, "circuit_breaker": cb}


async def health_snapshot(settings: Settings) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        api_task = check_api(client, settings)
        tox_redis_task = check_toxiproxy(client, settings.proxy_api_map["redis"])
        tox_db_task = check_toxiproxy(client, settings.proxy_api_map["postgres"])
        docker_task = asyncio.to_thread(docker_status, settings)
        api, tox_redis, tox_db, docker = await asyncio.gather(
            api_task, tox_redis_task, tox_db_task, docker_task,
        )
    toxiproxy = {"toxiproxy-redis": tox_redis, "toxiproxy-db": tox_db}

    components = []
    for comp in KNOWN_COMPONENTS:
        cid = comp["id"]
        if cid == "api":
            app = {"status": api["status"], "source": f"GET {api['url']}",
                   "detail": api["detail"], "latency_ms": api["latency_ms"]}
        elif cid in ("redis", "postgres"):
            app = _app_view_for_datastore(api, cid)
        else:
            t = toxiproxy[cid]
            app = {"status": t["status"], "source": f"GET {t['url']}/proxies",
                   "detail": t["detail"], "latency_ms": t["latency_ms"],
                   "proxies": t["proxies"], "fault_target": _TOXIPROXY_TARGET[cid]}
        components.append({**comp, "container": _container_view(docker, comp["service"]),
                           "application": app})

    statuses = [c["application"]["status"] for c in components]
    if all(s == "healthy" for s in statuses):
        overall = "healthy"
    elif all(s in ("unreachable", "unknown", "down") for s in statuses):
        overall = "unreachable"
    else:
        overall = "degraded"
    active_faults = [
        {"proxy_api": cid, "proxy": p["name"], "enabled": p["enabled"], "toxics": p["toxics"]}
        for cid, t in toxiproxy.items() for p in t["proxies"] if p["toxics"] or not p["enabled"]
    ]
    return {
        "checked_at": _now(),
        "overall": overall,
        "components": components,
        "docker": {"available": docker["available"], "reason": docker["reason"],
                   "services": docker["services"]},
        "active_faults": active_faults,
    }


def _now() -> str:
    from stacktester.server.store import utc_now
    return utc_now()
