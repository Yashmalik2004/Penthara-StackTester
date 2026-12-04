"""Shared test safety net: tests must never reach a live Toxiproxy instance,
real Docker logs or the OpenAI API.

Executor cleanup verification reads Toxiproxy state. Tests that do not install
their own stubs get a clean, in-memory answer instead of a real HTTP call, and
any attempt to reset an instance fails loudly.
"""
from __future__ import annotations

from typing import Any

import pytest

from stacktester import evidence, executor


@pytest.fixture(autouse=True)
def _no_live_toxiproxy(monkeypatch: pytest.MonkeyPatch) -> None:
    def clean_proxy(base_url: str, proxy_name: str) -> dict[str, Any]:
        return {"name": proxy_name, "enabled": True, "toxics": []}

    def no_reset(base_url: str) -> None:
        raise AssertionError(f"test attempted a real Toxiproxy reset of {base_url}")

    monkeypatch.setattr(executor, "_get_proxy", clean_proxy)
    monkeypatch.setattr(executor, "_list_proxies", lambda base_url: {})
    monkeypatch.setattr(executor, "_reset_toxiproxy", no_reset)


class _NoDockerLogs:
    """Stand-in for ``docker compose logs``: records commands, returns no output."""

    def __call__(self, cmd: list[str], **kwargs: Any) -> Any:
        return type("Proc", (), {"returncode": 0, "stdout": "", "stderr": ""})()


@pytest.fixture(autouse=True)
def _no_live_docker_or_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    original_run = evidence.subprocess.run

    def guarded_run(cmd: Any, *a: Any, **k: Any) -> Any:
        if isinstance(cmd, (list, tuple)) and list(cmd[:2]) == ["docker", "compose"]:
            return _NoDockerLogs()(list(cmd), **k)
        return original_run(cmd, *a, **k)

    # evidence.collect_window_logs defaults to subprocess.run when no runner is given.
    monkeypatch.setattr(evidence.subprocess, "run", guarded_run)
    # No test may build a real ChatOpenAI client from the developer's environment.
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
