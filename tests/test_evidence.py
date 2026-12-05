"""Experiment-specific evidence collection for the Analyzer (no Docker access: runners are faked)."""
from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from typing import Any

import pytest

from stacktester import evidence
from stacktester.evidence import (
    LogWindow,
    build_evidence,
    build_timeline,
    classify_line,
    collect_window_logs,
    experiment_window,
    log_evidence_from_text,
    parse_timestamp,
    select_log_entries,
)
from stacktester.models import ResilienceTest

START = "2026-12-04T05:50:42.053650+00:00"
END = "2026-12-04T05:51:41.888798+00:00"
CLEANUP = "2026-12-04T05:51:15.420840+00:00"

EXPERIMENT = ResilienceTest(
    experiment_id="exp-db-partition-05", target_service="postgres", fault_type="partition",
    duration_seconds=30, rationale="partition postgres", expected_impact="503s",
    risk_level="high", rollback="re-enable proxy",
)


def _req(ts: str, ok: bool = True) -> dict[str, Any]:
    return {"method": "PUT", "target_service": "postgres", "endpoint": "/db/k", "key": "k",
            "success": ok, "status_code": 200 if ok else 503, "response_time_ms": 10.0,
            "app_latency_ms": None, "value_matches": None,
            "error_type": None if ok else "http_error",
            "error": None if ok else "HTTP 503: postgres unavailable", "timestamp": ts}


def make_result(**overrides: Any) -> dict[str, Any]:
    result = {
        "experiment_id": "exp-db-partition-05", "target_service": "postgres",
        "fault_type": "partition", "status": "degraded", "inject_ok": True, "cleanup_ok": True,
        "started_at": START, "finished_at": END, "cleanup_completed_at": CLEANUP,
        "observations": {
            "baseline": [{"observations": [_req("2026-12-04T05:50:42.5+00:00")]}],
            "during_fault": [{"observations": [_req("2026-12-04T05:50:44.427096+00:00", ok=False)]}],
            "recovery": [{"observations": [_req("2026-12-04T05:51:30+00:00")]}],
        },
        "metrics": {"recovery_status": "recovered", "recovery_time_seconds": 14.24},
        "health_response": {"status": "degraded", "checks": {
            "redis": "ok", "postgres": "error: connect failed",
            "cb_postgres": {"state": "open", "failure_count": 4}}},
        "baseline_health": {"checked_at": START, "status": "healthy", "ready": True,
                            "open_circuit_breakers": [],
                            "body": {"checks": {"cb_postgres": {"state": "closed", "failure_count": 0}}}},
    }
    result.update(overrides)
    return result


class FakeDocker:
    """Fake ``docker compose logs`` that (like a misbehaving daemon) ignores --since/--until."""

    def __init__(self, outputs: dict[str, Any]) -> None:
        self.outputs = outputs
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> Any:
        self.commands.append(cmd)
        out = self.outputs.get(cmd[-1], "")
        if isinstance(out, BaseException):
            raise out
        if isinstance(out, tuple):   # (returncode, stderr)
            return subprocess.CompletedProcess(cmd, out[0], "", out[1])
        return subprocess.CompletedProcess(cmd, 0, out, "")


# ── timestamps & timeline ───────────────────────────────────

def test_parse_timestamp_handles_docker_nanoseconds_z_and_offsets() -> None:
    a = parse_timestamp("2026-12-04T05:50:44.437837803Z")
    b = parse_timestamp("2026-12-04T11:20:44.437837+05:30")
    c = parse_timestamp("2026-12-04 05:50:44")               # naive → UTC
    assert a == b == datetime(2026, 12, 4, 5, 50, 44, 437837, tzinfo=timezone.utc)
    assert c is not None and c.tzinfo is not None and c.hour == 5
    assert parse_timestamp("not a time") is None and parse_timestamp(None) is None


def test_timeline_marks_recorded_derived_and_unavailable() -> None:
    old = build_timeline(make_result())          # pre-change result: no fault_injected_at
    events = {e["event"]: e for e in old["events"]}
    assert events["experiment_started"]["basis"] == "recorded"
    assert events["fault_injected"]["basis"] == "derived"
    assert events["fault_injected"]["timestamp"] == "2026-12-04T05:50:44.427096Z"
    assert events["fault_removed"]["timestamp"] == "2026-12-04T05:51:15.420840Z"
    assert events["recovery_confirmed"]["basis"] == "derived"
    assert events["recovery_confirmed"]["timestamp"] == "2026-12-04T05:51:29.660840Z"
    assert any("approximated" in item for item in old["limitations"])

    new = build_timeline(make_result(fault_injected_at="2026-12-04T05:50:43.968+00:00"))
    events = {e["event"]: e for e in new["events"]}
    assert events["fault_injected"]["basis"] == "recorded"
    assert not new["limitations"]


# ── 1. logs filtered to the experiment window ───────────────

def test_logs_are_filtered_to_the_experiment_window() -> None:
    window = experiment_window(make_result())
    assert window.applied and window.basis == "experiment"
    docker = FakeDocker({"api": (
        "2026-12-04T05:40:00.000000001Z ERROR api: pg INSERT failed after retries (earlier run)\n"
        "2026-12-04T05:50:47.446356089Z 2026-12-04 05:50:47,445 ERROR api: pg INSERT failed after retries\n"
        "2026-12-04T06:10:00.000000000Z ERROR api: something much later\n")})
    logs = collect_window_logs(window, services=["api"], runner=docker)

    cmd = docker.commands[0]
    assert cmd[:3] == ["docker", "compose", "logs"] and "--timestamps" in cmd
    assert cmd[cmd.index("--since") + 1] == "2026-12-04T05:50:37.053650Z"   # start − 5 s, UTC
    assert cmd[cmd.index("--until") + 1] == "2026-12-04T05:51:46.888798Z"   # end + 5 s
    api = logs.services["api"]
    assert [ln.text for ln in api.lines] == [
        "2026-12-04 05:50:47,445 ERROR api: pg INSERT failed after retries"]
    assert api.lines_outside_window == 2


# ── 2. API errors survive prioritisation ────────────────────

def test_relevant_api_errors_are_preserved_under_a_small_budget() -> None:
    noise = "\n".join(f"2026-12-04T05:50:{50 + i % 9:02d}.{i:06d}Z INFO: 172.22.0.1:{i} - "
                      f"\"GET /items/{chr(97 + i % 26)}{chr(97 + i // 26 % 26)} HTTP/1.1\" 200 OK {'x' * 80}"
                      for i in range(400))
    text = ("2026-12-04T05:50:43.000000Z 2026-12-04 05:50:43,000 ERROR api: pg INSERT failed after retries\n"
            + noise + "\n"
            "2026-12-04T05:51:00.000000Z INFO: 172.22.0.1:1 - \"PUT /db/k HTTP/1.1\" 503 Service Unavailable\n")
    logs = log_evidence_from_text({
        "api": text,
        "toxiproxy-db": "2026-12-04T05:50:43.968Z {\"level\":\"info\",\"name\":\"postgres\",\"message\":\"Terminated proxy\"}",
    })
    selected = select_log_entries(logs, budget_chars=1500)
    api = "\n".join(selected["api"]["entries"])
    assert "pg INSERT failed after retries" in api                  # first line, not the tail
    assert "503 Service Unavailable" in api
    assert "[api_error]" in api
    assert any("Terminated proxy" in e for e in selected["toxiproxy-db"]["entries"])
    assert selected["api"]["lines_omitted"] > 0
    # Old strategy (keep the last N chars) would have lost the first error:
    assert "pg INSERT failed" not in text[-1500:]


def test_classification_priorities() -> None:
    assert classify_line("api", "ERROR api: redis GET failed after retries") == "api_error"
    assert classify_line("api", "WARNING api.circuitbreaker: CB[postgres]: CLOSED → OPEN (failures=3)") == "circuit_breaker"
    assert classify_line("api", "Retrying in 1 seconds as it raised ConnectionRefusedError: Connect call failed ('172.22.0.4', 15432)") == "exception"
    assert classify_line("toxiproxy-db", "{\"level\":\"warn\",\"message\":\"Source terminated\",\"error\":\"use of closed network connection\"}") == "db_connection"
    assert classify_line("toxiproxy-redis", "{\"level\":\"info\",\"message\":\"Added toxic\"}") == "toxiproxy_event"
    assert classify_line("redis", "Ready to accept connections tcp") == "recovery"
    assert classify_line("api", "INFO: \"GET /health HTTP/1.1\" 200 OK") == "info"


def test_repeated_lines_are_collapsed_with_counts() -> None:
    lines = "\n".join(f"2026-12-04T05:50:{45 + i:02d}.000Z ERROR api: pg SELECT failed after retries: "
                      f"[Errno 111] Connect call failed ('172.22.0.4', 15432)" for i in range(5))
    selected = select_log_entries(log_evidence_from_text({"api": lines}))
    assert selected["api"]["entries_selected"] == 1
    assert "(x5, last 2026-12-04T05:50:49Z)" in selected["api"]["entries"][0]


# ── 3. unrelated experiments excluded ───────────────────────

def test_logs_from_other_experiments_are_excluded() -> None:
    window = experiment_window(make_result())
    docker = FakeDocker({
        "api": "2026-12-04T05:49:58.000Z INFO: \"PUT /db/stprobe-exp-db-timeout-04-aaaa HTTP/1.1\" 503\n"
               "2026-12-04T05:50:50.000Z INFO: \"PUT /db/stprobe-exp-db-partition-05-bbbb HTTP/1.1\" 503\n"
               "2026-12-04T05:52:30.000Z INFO: \"PUT /kv/stprobe-exp-redis-next-06-cccc HTTP/1.1\" 200\n",
    })
    logs = collect_window_logs(window, services=["api"], runner=docker)
    entries = "\n".join(select_log_entries(logs)["api"]["entries"])
    assert "exp-db-partition-05" in entries
    assert "exp-db-timeout-04" not in entries and "exp-redis-next-06" not in entries


# ── 4. missing timestamps handled explicitly ────────────────

def test_missing_timestamps_fall_back_with_an_explicit_limitation() -> None:
    result = make_result(started_at="", finished_at="", cleanup_completed_at=None,
                         observations={"baseline": [], "during_fault": [], "recovery": []})
    window = experiment_window(result)
    assert not window.applied and window.basis == "unavailable"
    docker = FakeDocker({"api": "ERROR api: line without a timestamp"})
    logs = collect_window_logs(window, services=["api"], runner=docker)
    assert "--tail" in docker.commands[0] and "--since" not in docker.commands[0]
    assert logs.services["api"].lines[0].timestamp is None          # kept, but flagged
    assert any("could not be restricted to the experiment window" in s for s in logs.limitations)

    ev = build_evidence(EXPERIMENT, result, metrics=None, resilience=None, probe_errors={}, logs=logs)
    assert ev["service_logs"]["window"]["applied"] is False
    joined = " ".join(ev["evidence_limitations"])
    assert "Experiment start or end time is missing" in joined
    assert "Performance metrics are unavailable" in joined


def test_window_falls_back_to_probe_timestamps() -> None:
    window = experiment_window(make_result(started_at="", finished_at=""))
    assert window.applied and window.basis == "probes"


# ── 5. all five services, including failures ───────────────

def test_all_five_services_are_handled_safely() -> None:
    window = experiment_window(make_result())
    docker = FakeDocker({
        "api": "2026-12-04T05:50:47.4Z ERROR api: pg INSERT failed after retries",
        "redis": "",                                                   # nothing logged
        "postgres": (1, "no such service: postgres"),                   # compose error
        "toxiproxy-redis": subprocess.TimeoutExpired(cmd="docker", timeout=15),
        "toxiproxy-db": "2026-12-04T05:50:43.968Z {\"level\":\"info\",\"message\":\"Terminated proxy\"}",
    })
    logs = collect_window_logs(window, runner=docker)
    assert list(logs.services) == evidence.COMPOSE_SERVICES
    status = {svc: sl.status for svc, sl in logs.services.items()}
    assert status == {"api": "ok", "redis": "empty", "postgres": "error",
                      "toxiproxy-redis": "error", "toxiproxy-db": "ok"}
    joined = " ".join(logs.limitations)
    assert "postgres (no such service: postgres)" in joined
    assert "toxiproxy-redis (log collection timed out)" in joined
    assert "No log lines inside the experiment window for: redis" in joined

    ev = build_evidence(EXPERIMENT, make_result(), metrics={}, resilience=None,
                        probe_errors={}, logs=logs)
    assert set(ev["service_logs"]["services"]) == set(evidence.COMPOSE_SERVICES)


def test_docker_missing_does_not_abort_collection() -> None:
    logs = collect_window_logs(LogWindow(None, None, "unavailable"), services=["api"],
                               runner=FakeDocker({"api": FileNotFoundError()}))
    assert logs.services["api"].error == "docker compose not found on PATH"


# ── structured evidence ─────────────────────────────────────

def test_structured_evidence_contains_every_required_part() -> None:
    logs = log_evidence_from_text(
        {"api": "2026-12-04T05:50:47Z WARNING api.circuitbreaker: CB[postgres]: CLOSED → OPEN (failures=3 >= threshold=3)"},
        window=experiment_window(make_result()))
    probe_errors = {"during_fault": [{"method": "PUT", "error": "HTTP 503: postgres circuit breaker OPEN — fast-failing", "count": 4}]}
    ev = build_evidence(EXPERIMENT, make_result(), metrics={"baseline": {"error_rate": 0.0}},
                        resilience={"overall_score": 22.0}, probe_errors=probe_errors, logs=logs)
    for key in ("experiment_id", "target_service", "fault_type", "fault_configuration", "timeline",
                "metrics", "health_checks", "circuit_breaker_transitions", "probe_errors",
                "service_logs", "resilience_assessment", "evidence_limitations"):
        assert key in ev, key
    assert ev["fault_configuration"] == {"parameters": "none (full partition)", "duration_seconds": 30}
    assert set(ev["metrics"]) == {"baseline", "during_fault", "recovery", "comparison"}
    sources = {t["source"] for t in ev["circuit_breaker_transitions"]}
    assert {"pre-flight health check", "api log", "probe errors (during_fault)"} <= sources
    log_t = next(t for t in ev["circuit_breaker_transitions"] if t["source"] == "api log")
    assert (log_t["breaker"], log_t["from"], log_t["to"]) == ("postgres", "CLOSED", "OPEN")
    summary = evidence.evidence_summary(ev)
    assert "entries" not in summary["services"]["api"]          # no log text persisted


@pytest.mark.parametrize("line", ["", "   "])
def test_blank_lines_ignored(line: str) -> None:
    assert evidence.parse_log_text("api", line) == []


# ── saved evidence (executor → run record → analysis) ───────

def test_saved_log_evidence_round_trips_through_json() -> None:
    import json

    from stacktester.evidence import (
        log_evidence_from_dict, log_evidence_to_dict, saved_evidence_overview,
    )

    window = experiment_window(make_result())
    logs = log_evidence_from_text(
        {"api": "2026-12-04T05:50:50.000Z ERROR CB[postgres]: CLOSED -> OPEN\n"
                "2026-12-04T05:52:30.000Z INFO outside the window"}, window=window)
    stored = json.loads(json.dumps(log_evidence_to_dict(logs)))
    restored = log_evidence_from_dict(stored)
    assert restored.window.since == window.since and restored.window.until == window.until
    assert [ln.text for ln in restored.services["api"].lines] == ["ERROR CB[postgres]: CLOSED -> OPEN"]
    assert restored.services["api"].lines_outside_window == 1
    assert select_log_entries(restored) == select_log_entries(logs)   # same LLM input either way
    overview = saved_evidence_overview(stored)
    assert overview["saved"] is True and overview["services"]["api"] == {"status": "ok", "lines": 1}
    assert saved_evidence_overview(None) == {"saved": False}


def test_saved_log_evidence_truncation_is_recorded() -> None:
    from stacktester.evidence import log_evidence_to_dict

    window = experiment_window(make_result())
    from datetime import timedelta

    from stacktester.evidence import iso
    text = "\n".join(f"{iso(window.since + timedelta(seconds=6 + i))} INFO line {i}" for i in range(10))
    stored = log_evidence_to_dict(log_evidence_from_text({"api": text}, window=window), max_lines=4)
    api = stored["services"]["api"]
    kept = len(api["lines"])
    assert kept == 4 and api["lines_not_saved"] > 0
    assert any("not saved" in lim for lim in stored["limitations"])
