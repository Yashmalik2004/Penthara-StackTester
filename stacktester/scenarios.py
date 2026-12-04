"""Pre-built failure scenarios wired to toxiproxy."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from stacktester.client import ToxiproxyClient

logger = logging.getLogger("stacktester.scenarios")


@dataclass
class ProxyTarget:
    """Identifies a toxiproxy sidecar + proxy name pair."""
    client: ToxiproxyClient
    proxy_name: str


@dataclass
class FailureScenarios:
    """
    Orchestrates fault-injection scenarios across multiple toxiproxy sidecars.

    Usage:
        redis_target = ProxyTarget(ToxiproxyClient("http://localhost:8474"), "redis")
        db_target    = ProxyTarget(ToxiproxyClient("http://localhost:8475"), "postgres")
        scenarios = FailureScenarios(targets={"redis": redis_target, "db": db_target})
    """
    targets: dict[str, ProxyTarget] = field(default_factory=dict)

    # ── Network partition (full cut) ─────────────────────────
    def partition(self, target_name: str) -> None:
        t = self._target(target_name)
        t.client.disable_proxy(t.proxy_name)
        logger.warning("PARTITION: %s is now unreachable", target_name)

    def heal_partition(self, target_name: str) -> None:
        t = self._target(target_name)
        t.client.enable_proxy(t.proxy_name)
        logger.info("HEALED: %s partition restored", target_name)

    # ── Latency injection ────────────────────────────────────
    def add_latency(
        self,
        target_name: str,
        latency_ms: int = 1000,
        jitter_ms: int = 200,
        stream: str = "downstream",
    ) -> None:
        t = self._target(target_name)
        t.client.add_toxic(
            proxy_name=t.proxy_name,
            toxic_name=f"{target_name}_latency",
            toxic_type="latency",
            stream=stream,
            attributes={"latency": latency_ms, "jitter": jitter_ms},
        )

    def remove_latency(self, target_name: str) -> None:
        t = self._target(target_name)
        t.client.remove_toxic(t.proxy_name, f"{target_name}_latency")

    # ── Bandwidth throttle ───────────────────────────────────
    def add_bandwidth_limit(
        self,
        target_name: str,
        rate_kb: int = 1,
        stream: str = "downstream",
    ) -> None:
        t = self._target(target_name)
        t.client.add_toxic(
            proxy_name=t.proxy_name,
            toxic_name=f"{target_name}_bandwidth",
            toxic_type="bandwidth",
            stream=stream,
            attributes={"rate": rate_kb},
        )

    def remove_bandwidth_limit(self, target_name: str) -> None:
        t = self._target(target_name)
        t.client.remove_toxic(t.proxy_name, f"{target_name}_bandwidth")

    # ── Timeout (stops data, then closes) ────────────────────
    def add_timeout(
        self,
        target_name: str,
        timeout_ms: int = 5000,
        stream: str = "downstream",
    ) -> None:
        t = self._target(target_name)
        t.client.add_toxic(
            proxy_name=t.proxy_name,
            toxic_name=f"{target_name}_timeout",
            toxic_type="timeout",
            stream=stream,
            attributes={"timeout": timeout_ms},
        )

    def remove_timeout(self, target_name: str) -> None:
        t = self._target(target_name)
        t.client.remove_toxic(t.proxy_name, f"{target_name}_timeout")

    # ── Slice (chop data into small bits with delay) ─────────
    def add_slicer(
        self,
        target_name: str,
        average_size: int = 10,
        size_variation: int = 5,
        delay_us: int = 50000,
        stream: str = "downstream",
    ) -> None:
        t = self._target(target_name)
        t.client.add_toxic(
            proxy_name=t.proxy_name,
            toxic_name=f"{target_name}_slicer",
            toxic_type="slicer",
            stream=stream,
            attributes={
                "average_size": average_size,
                "size_variation": size_variation,
                "delay": delay_us,
            },
        )

    def remove_slicer(self, target_name: str) -> None:
        t = self._target(target_name)
        t.client.remove_toxic(t.proxy_name, f"{target_name}_slicer")

    # ── Compound: flaky connection (partition for N seconds) ─
    def flaky_connection(self, target_name: str, down_seconds: float = 3.0) -> None:
        """Simulate a brief network blip."""
        self.partition(target_name)
        time.sleep(down_seconds)
        self.heal_partition(target_name)
        logger.info("FLAKY: %s was down for %.1fs", target_name, down_seconds)

    # ── Reset everything ─────────────────────────────────────
    def reset_all(self) -> None:
        for name, t in self.targets.items():
            t.client.reset()
            logger.info("RESET: %s", name)

    # ── Internal ─────────────────────────────────────────────
    def _target(self, name: str) -> ProxyTarget:
        if name not in self.targets:
            raise KeyError(f"unknown target '{name}', available: {list(self.targets)}")
        return self.targets[name]
