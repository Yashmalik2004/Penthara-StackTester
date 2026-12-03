"""Thin typed wrapper around the Toxiproxy HTTP API (v2)."""
from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger("stacktester.client")


class ToxiproxyClient:
    """Control a single toxiproxy instance via its REST API."""

    def __init__(self, base_url: str, timeout: float = 5.0) -> None:
        self._base = base_url.rstrip("/")
        self._client = httpx.Client(base_url=self._base, timeout=timeout)

    # ── Proxies ──────────────────────────────────────────────
    def list_proxies(self) -> dict[str, Any]:
        r = self._client.get("/proxies")
        r.raise_for_status()
        return r.json()

    def get_proxy(self, name: str) -> dict[str, Any]:
        r = self._client.get(f"/proxies/{name}")
        r.raise_for_status()
        return r.json()

    def disable_proxy(self, name: str) -> None:
        """Completely disable a proxy (simulates full network partition)."""
        r = self._client.post(f"/proxies/{name}", json={"enabled": False})
        r.raise_for_status()
        logger.info("proxy '%s' DISABLED", name)

    def enable_proxy(self, name: str) -> None:
        r = self._client.post(f"/proxies/{name}", json={"enabled": True})
        r.raise_for_status()
        logger.info("proxy '%s' ENABLED", name)

    # ── Toxics ───────────────────────────────────────────────
    def list_toxics(self, proxy_name: str) -> list[dict[str, Any]]:
        r = self._client.get(f"/proxies/{proxy_name}/toxics")
        r.raise_for_status()
        return r.json()

    def add_toxic(
        self,
        proxy_name: str,
        toxic_name: str,
        toxic_type: str,
        stream: str = "downstream",
        toxicity: float = 1.0,
        attributes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": toxic_name,
            "type": toxic_type,
            "stream": stream,
            "toxicity": toxicity,
            "attributes": attributes or {},
        }
        r = self._client.post(f"/proxies/{proxy_name}/toxics", json=payload)
        r.raise_for_status()
        logger.info("toxic '%s' (%s) added to proxy '%s'", toxic_name, toxic_type, proxy_name)
        return r.json()

    def remove_toxic(self, proxy_name: str, toxic_name: str) -> None:
        r = self._client.delete(f"/proxies/{proxy_name}/toxics/{toxic_name}")
        r.raise_for_status()
        logger.info("toxic '%s' removed from proxy '%s'", toxic_name, proxy_name)

    def update_toxic(
        self,
        proxy_name: str,
        toxic_name: str,
        attributes: dict[str, Any],
    ) -> dict[str, Any]:
        r = self._client.patch(
            f"/proxies/{proxy_name}/toxics/{toxic_name}",
            json={"attributes": attributes},
        )
        r.raise_for_status()
        return r.json()

    # ── Reset ────────────────────────────────────────────────
    def reset(self) -> None:
        """Remove all toxics and re-enable all proxies."""
        r = self._client.post("/reset")
        r.raise_for_status()
        logger.info("toxiproxy RESET on %s", self._base)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ToxiproxyClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()
