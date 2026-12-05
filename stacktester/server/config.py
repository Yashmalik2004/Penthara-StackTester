"""Control-plane settings, read once from environment variables.

Defaults match the local Docker Compose stack and the CLI entry points.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from stacktester.executor import (
    DEFAULT_BANDWIDTH_PROBE_PAYLOAD_BYTES,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_HEALTHCHECK_URL,
    DEFAULT_PREFLIGHT_TIMEOUT_SECONDS,
    DEFAULT_PROXY_API_MAP,
    DEFAULT_RECOVERY_WINDOW_SECONDS,
)
from stacktester.probe import DEFAULT_API_BASE_URL

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def _number(name: str, default: float, minimum: float = 0.0, maximum: float = 3600.0) -> float:
    """Numeric env var, clamped to [minimum, maximum]; invalid values fall back to default."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return min(max(value, minimum), maximum)


def _csv(name: str, default: str) -> list[str]:
    return [v.strip() for v in _env(name, default).split(",") if v.strip()]


@dataclass(frozen=True)
class Settings:
    project_root: Path
    data_dir: Path
    reports_dir: Path
    compose_file: Path
    api_base_url: str
    healthcheck_url: str
    proxy_api_map: dict[str, str] = field(default_factory=dict)
    cors_origins: list[str] = field(default_factory=list)
    compose_project: str | None = None
    max_compose_bytes: int = 256 * 1024
    max_duration_seconds: int = 600
    max_log_lines: int = 2000
    # Experiment reliability (passed to the executor as ExecutorState keys)
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS
    recovery_window_seconds: float = DEFAULT_RECOVERY_WINDOW_SECONDS
    preflight_timeout_seconds: float = DEFAULT_PREFLIGHT_TIMEOUT_SECONDS
    bandwidth_probe_payload_bytes: int = DEFAULT_BANDWIDTH_PROBE_PAYLOAD_BYTES

    def executor_options(self) -> dict[str, float | int]:
        return {
            "cooldown_seconds": self.cooldown_seconds,
            "recovery_window_seconds": self.recovery_window_seconds,
            "preflight_timeout_seconds": self.preflight_timeout_seconds,
            "bandwidth_probe_payload_bytes": self.bandwidth_probe_payload_bytes,
        }

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    @property
    def plans_dir(self) -> Path:
        return self.data_dir / "plans"

    @property
    def batches_dir(self) -> Path:
        """Multi-experiment analysis batches (one JSON file each)."""
        return self.data_dir / "batches"

    @property
    def activity_file(self) -> Path:
        return self.data_dir / "activity.jsonl"

    @property
    def legacy_execution_report(self) -> Path:
        return self.project_root / "execution_report.json"

    @property
    def openai_key_configured(self) -> bool:
        return bool(os.environ.get("OPENAI_API_KEY", "").strip())


def load_settings() -> Settings:
    root = Path(_env("STACKTESTER_PROJECT_ROOT", str(_REPO_ROOT))).resolve()
    data_dir = Path(_env("STACKTESTER_DATA_DIR", str(root / "data"))).resolve()
    return Settings(
        project_root=root,
        data_dir=data_dir,
        # The analyzer writes to the relative path "reports"; the server is
        # expected to run from the project root so both locations coincide.
        reports_dir=(root / "reports").resolve(),
        compose_file=(root / "docker-compose.yml").resolve(),
        api_base_url=_env("STACKTESTER_API_BASE_URL", DEFAULT_API_BASE_URL).rstrip("/"),
        healthcheck_url=_env("STACKTESTER_HEALTHCHECK_URL", DEFAULT_HEALTHCHECK_URL),
        proxy_api_map={
            "redis": _env("STACKTESTER_TOXIPROXY_REDIS_URL", DEFAULT_PROXY_API_MAP["redis"]),
            "postgres": _env("STACKTESTER_TOXIPROXY_POSTGRES_URL", DEFAULT_PROXY_API_MAP["postgres"]),
        },
        compose_project=os.environ.get("STACKTESTER_COMPOSE_PROJECT", "").strip() or None,
        cors_origins=_csv(
            "STACKTESTER_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173",
        ),
        cooldown_seconds=_number("STACKTESTER_COOLDOWN_SECONDS", DEFAULT_COOLDOWN_SECONDS),
        recovery_window_seconds=_number("STACKTESTER_RECOVERY_WINDOW_SECONDS",
                                        DEFAULT_RECOVERY_WINDOW_SECONDS),
        preflight_timeout_seconds=_number("STACKTESTER_PREFLIGHT_TIMEOUT_SECONDS",
                                          DEFAULT_PREFLIGHT_TIMEOUT_SECONDS),
        bandwidth_probe_payload_bytes=int(_number(
            "STACKTESTER_BANDWIDTH_PAYLOAD_BYTES", DEFAULT_BANDWIDTH_PROBE_PAYLOAD_BYTES,
            maximum=8192)),
    )
