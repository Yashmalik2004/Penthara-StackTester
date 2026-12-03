"""Parse docker-compose.yml into structured ServiceInfo + DependencyGraph."""
from __future__ import annotations

import re
from typing import Any

import yaml

from stacktester.models import (
    DependencyEdge,
    DependencyGraph,
    ServiceInfo,
    ServiceRole,
)

# Heuristic: image name substring → role mapping
_IMAGE_ROLE_MAP: list[tuple[re.Pattern[str], ServiceRole]] = [
    (re.compile(r"redis", re.I), ServiceRole.CACHE),
    (re.compile(r"memcache", re.I), ServiceRole.CACHE),
    (re.compile(r"postgres|mysql|mariadb|mongo|cockroach", re.I), ServiceRole.DATASTORE),
    (re.compile(r"rabbit|kafka|nats|pulsar", re.I), ServiceRole.QUEUE),
    (re.compile(r"toxiproxy|envoy|nginx|haproxy|traefik", re.I), ServiceRole.PROXY),
]


def _classify_image(image: str | None) -> ServiceRole:
    if not image:
        return ServiceRole.APPLICATION
    for pattern, role in _IMAGE_ROLE_MAP:
        if pattern.search(image):
            return role
    return ServiceRole.APPLICATION


def _extract_depends_on(raw: Any) -> list[tuple[str, str | None]]:
    """Return list of (service_name, condition|None) from depends_on field."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [(s, None) for s in raw]
    if isinstance(raw, dict):
        return [(svc, cfg.get("condition") if isinstance(cfg, dict) else None)
                for svc, cfg in raw.items()]
    return []


def _normalize_env(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    if isinstance(raw, list):
        out: dict[str, str] = {}
        for item in raw:
            if "=" in str(item):
                k, _, v = str(item).partition("=")
                out[k] = v
        return out
    return {}


def parse_compose(content: str) -> dict[str, ServiceInfo]:
    """Parse raw docker-compose YAML string into ServiceInfo dict."""
    data = yaml.safe_load(content)
    services_raw: dict[str, Any] = data.get("services", {})

    services: dict[str, ServiceInfo] = {}
    for name, cfg in services_raw.items():
        cfg = cfg or {}

        # resolve YAML anchors (<<: *alias merges are already resolved by pyyaml)
        image = cfg.get("image")
        build_ctx = cfg.get("build")
        if isinstance(build_ctx, dict):
            build_ctx = build_ctx.get("context", str(build_ctx))
        elif build_ctx is not None:
            build_ctx = str(build_ctx)

        deps_raw = _extract_depends_on(cfg.get("depends_on"))
        ports = cfg.get("ports", [])
        if ports:
            ports = [str(p) for p in ports]

        services[name] = ServiceInfo(
            name=name,
            image=image,
            build=build_ctx,
            role=_classify_image(image),
            ports=ports,
            depends_on=[d[0] for d in deps_raw],
            environment=_normalize_env(cfg.get("environment")),
            has_healthcheck="healthcheck" in cfg,
            has_volumes="volumes" in cfg,
        )

    return services


def build_dependency_graph(services: dict[str, ServiceInfo]) -> DependencyGraph:
    """Build directed dependency graph from parsed services."""
    edges: list[DependencyEdge] = []
    adjacency: dict[str, list[str]] = {name: [] for name in services}
    reverse_adjacency: dict[str, list[str]] = {name: [] for name in services}

    for name, svc in services.items():
        for dep in svc.depends_on:
            edges.append(DependencyEdge(source=name, target=dep))
            adjacency[name].append(dep)
            if dep not in reverse_adjacency:
                reverse_adjacency[dep] = []
            reverse_adjacency[dep].append(name)

    return DependencyGraph(
        services=services,
        edges=edges,
        adjacency=adjacency,
        reverse_adjacency=reverse_adjacency,
    )
