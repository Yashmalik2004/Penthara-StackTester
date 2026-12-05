"""Experiment-specific evidence for the Resilience Analysis Agent.

Builds, deterministically and without any LLM involvement:

* the experiment **timeline** from timestamps the executor recorded (start, fault
  injection, fault removal, recovery, end), labelling each one as ``recorded``,
  ``derived`` or ``unavailable``;
* **service logs restricted to the experiment window**, read with
  ``docker compose logs --timestamps --since/--until`` and re-filtered in Python
  on Docker's own (UTC) line timestamps;
* a **prioritised log selection** that keeps the most relevant lines from every
  service (API errors, exceptions, circuit-breaker transitions, connection
  failures, Toxiproxy events, recovery) within a fixed character budget,
  instead of concatenating everything and keeping the tail;
* the **structured evidence object** handed to the LLM.

Nothing here reads or changes Docker containers beyond ``docker compose logs``.
"""
from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

EVIDENCE_SCHEMA_VERSION = "1.0"
COMPOSE_SERVICES = ["api", "redis", "postgres", "toxiproxy-redis", "toxiproxy-db"]

WINDOW_PADDING_SECONDS = 5.0      # clock skew between host and Docker, log flush delay
FALLBACK_TAIL_LINES = 100         # only when the experiment window is unknown
LOG_BUDGET_CHARS = 12000          # total characters of selected log entries
MAX_ENTRY_CHARS = 400             # one selected line
MAX_GROUPS_PER_CATEGORY = 20      # per service, in the first (fair) selection pass
DOCKER_LOGS_TIMEOUT_SECONDS = 15

# (category, priority) — lower priority value = more important.
CATEGORY_PRIORITY = {
    "api_error": 1,
    "exception": 2,
    "circuit_breaker": 3,
    "db_connection": 4,
    "redis_connection": 5,
    "toxiproxy_event": 6,
    "recovery": 7,
    "info": 8,
}

Runner = Callable[..., Any]


# ── Timestamps ───────────────────────────────────────────────

_TS_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\s?(.*)$")
_FRACTION = re.compile(r"\.(\d+)")


def parse_timestamp(value: Any) -> datetime | None:
    """Parse ISO-8601 / RFC 3339 (incl. ``Z`` and nanoseconds) into an aware UTC datetime.

    Naive timestamps are interpreted as UTC (the executor and Docker both record UTC).
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace(" ", "T", 1) if "T" not in value else value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    text = _FRACTION.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def _docker_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ── Timeline ─────────────────────────────────────────────────

def _stage_timestamps(result: Mapping[str, Any], stage: str) -> list[datetime]:
    observations = result.get("observations")
    cycles = observations.get(stage) if isinstance(observations, Mapping) else None
    out: list[datetime] = []
    for cycle in cycles if isinstance(cycles, list) else []:
        if not isinstance(cycle, Mapping):
            continue
        for req in cycle.get("observations") or []:
            ts = parse_timestamp(req.get("timestamp")) if isinstance(req, Mapping) else None
            if ts:
                out.append(ts)
    return sorted(out)


def _event(name: str, ts: datetime | None, basis: str, note: str) -> dict[str, Any]:
    return {"event": name, "timestamp": iso(ts), "basis": basis if ts else "unavailable",
            "note": note}


def build_timeline(result: Mapping[str, Any]) -> dict[str, Any]:
    """Experiment timeline from recorded timestamps; every value states its basis."""
    metrics = result.get("metrics") if isinstance(result.get("metrics"), Mapping) else {}
    inject_ok = result.get("inject_ok") is not False
    started = parse_timestamp(result.get("started_at"))
    finished = parse_timestamp(result.get("finished_at"))
    cleanup = parse_timestamp(result.get("cleanup_completed_at"))
    baseline = _stage_timestamps(result, "baseline")
    during = _stage_timestamps(result, "during_fault")
    recovery = _stage_timestamps(result, "recovery")
    limitations: list[str] = []

    events = [_event("experiment_started", started, "recorded", "executor start of the experiment")]
    if baseline:
        events.append(_event("baseline_probes", baseline[0], "recorded",
                             f"{len(baseline)} baseline request(s) until {iso(baseline[-1])}"))

    injected = parse_timestamp(result.get("fault_injected_at"))
    if not inject_ok:
        events.append(_event("fault_injected", None, "unavailable",
                             "fault injection failed; no fault was active"))
    elif injected:
        events.append(_event("fault_injected", injected, "recorded",
                             "Toxiproxy accepted the fault"))
    elif during:
        events.append(_event("fault_injected", during[0], "derived",
                             "not recorded by this executor version; approximated by the first "
                             "during-fault probe (the fault became active shortly before)"))
        limitations.append("Fault activation time was not recorded; it is approximated by the "
                           "first during-fault probe.")
    else:
        events.append(_event("fault_injected", None, "unavailable", "no timestamp recorded"))
        limitations.append("Fault activation time is unavailable.")

    if during:
        events.append(_event("during_fault_probes", during[0], "recorded",
                             f"{len(during)} during-fault request(s) until {iso(during[-1])}"))
    events.append(_event("fault_removed", cleanup, "recorded",
                         "cleanup completed and verified" if cleanup else
                         "cleanup did not complete; fault removal time unknown"))
    if inject_ok and not cleanup:
        limitations.append("Fault removal time is unavailable (cleanup did not complete).")

    rtime = metrics.get("recovery_time_seconds") if isinstance(metrics, Mapping) else None
    rstatus = metrics.get("recovery_status") if isinstance(metrics, Mapping) else None
    if rstatus == "recovered" and cleanup and isinstance(rtime, (int, float)):
        events.append(_event("recovery_confirmed", cleanup + timedelta(seconds=float(rtime)),
                             "derived", f"fault removal + recovery_time_seconds ({rtime} s)"))
    else:
        events.append(_event("recovery_confirmed", None, "unavailable",
                             f"recovery_status is {rstatus or 'unknown'}; no confirmed recovery time"))
    if recovery:
        events.append(_event("recovery_probes", recovery[0], "recorded",
                             f"{len(recovery)} recovery request(s) until {iso(recovery[-1])}"))
    events.append(_event("experiment_finished", finished, "recorded",
                         "executor end of the experiment"))
    if not started or not finished:
        limitations.append("Experiment start or end time is missing from the stored result.")
    return {"events": events, "limitations": limitations}


@dataclass
class LogWindow:
    since: datetime | None
    until: datetime | None
    basis: str                    # "experiment" | "probes" | "unavailable"
    padding_seconds: float = WINDOW_PADDING_SECONDS

    @property
    def applied(self) -> bool:
        return self.since is not None and self.until is not None

    def contains(self, ts: datetime) -> bool:
        return bool(self.since and self.until and self.since <= ts <= self.until)

    def public(self) -> dict[str, Any]:
        return {"since": iso(self.since), "until": iso(self.until), "basis": self.basis,
                "applied": self.applied, "padding_seconds": self.padding_seconds,
                "timezone": "UTC"}


def experiment_window(result: Mapping[str, Any],
                      padding_seconds: float = WINDOW_PADDING_SECONDS) -> LogWindow:
    """[start - padding, end + padding] from the experiment's recorded timestamps."""
    started = parse_timestamp(result.get("started_at"))
    finished = parse_timestamp(result.get("finished_at"))
    basis = "experiment"
    if not started or not finished:
        stamps = [ts for stage in ("baseline", "during_fault", "recovery")
                  for ts in _stage_timestamps(result, stage)]
        cleanup = parse_timestamp(result.get("cleanup_completed_at"))
        if cleanup:
            stamps.append(cleanup)
        if stamps:
            started = started or min(stamps)
            finished = finished or max(stamps)
            basis = "probes"
    if not started or not finished or finished < started:
        return LogWindow(None, None, "unavailable", padding_seconds)
    pad = timedelta(seconds=padding_seconds)
    return LogWindow(started - pad, finished + pad, basis, padding_seconds)


# ── Log collection ───────────────────────────────────────────

@dataclass
class LogLine:
    service: str
    timestamp: datetime | None
    text: str


@dataclass
class ServiceLogs:
    service: str
    status: str = "ok"            # ok | empty | error
    error: str | None = None
    lines: list[LogLine] = field(default_factory=list)
    lines_outside_window: int = 0


@dataclass
class LogEvidence:
    window: LogWindow
    services: dict[str, ServiceLogs]
    limitations: list[str] = field(default_factory=list)
    collected_at: str = ""


def parse_log_text(service: str, text: str) -> list[LogLine]:
    """Split ``docker compose logs --timestamps --no-log-prefix`` output into lines."""
    out: list[LogLine] = []
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        # Tolerate an optional "service-1  | " prefix (older compose / no --no-log-prefix).
        if " | " in line[:60]:
            head, rest = line.split(" | ", 1)
            if not _TS_PREFIX.match(head.strip()):
                line = rest
        m = _TS_PREFIX.match(line)
        ts = parse_timestamp(m.group(1)) if m else None
        out.append(LogLine(service, ts, m.group(2) if (m and ts) else line))
    return out


def collect_window_logs(
    window: LogWindow,
    services: list[str] | None = None,
    compose_project_dir: str | None = None,
    runner: Runner | None = None,
) -> LogEvidence:
    """Read each service's logs for the experiment window (read-only ``docker compose logs``)."""
    runner = runner or subprocess.run
    services = services or COMPOSE_SERVICES
    evidence = LogEvidence(window=window, services={},
                           collected_at=datetime.now(timezone.utc).isoformat())
    if not window.applied:
        evidence.limitations.append(
            "Experiment timestamps are unavailable, so logs could not be restricted to the "
            f"experiment window; the most recent {FALLBACK_TAIL_LINES} lines per service were "
            "used and may include events from other experiments.")
    for svc in services:
        cmd = ["docker", "compose", "logs", "--no-color", "--timestamps", "--no-log-prefix"]
        if window.applied:
            cmd += ["--since", _docker_time(window.since), "--until", _docker_time(window.until)]
        else:
            cmd += ["--tail", str(FALLBACK_TAIL_LINES)]
        cmd.append(svc)
        logs = ServiceLogs(service=svc)
        try:
            proc = runner(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=DOCKER_LOGS_TIMEOUT_SECONDS,
                          cwd=compose_project_dir)
            if getattr(proc, "returncode", 0) not in (0, None):
                logs.status = "error"
                logs.error = (proc.stderr or "").strip()[:300] or f"exit code {proc.returncode}"
            else:
                logs.lines = parse_log_text(svc, proc.stdout or "")
        except subprocess.TimeoutExpired:
            logs.status, logs.error = "error", "log collection timed out"
        except FileNotFoundError:
            logs.status, logs.error = "error", "docker compose not found on PATH"
        except Exception as exc:  # noqa: BLE001 — evidence collection must never abort analysis
            logs.status, logs.error = "error", f"error collecting logs: {exc}"[:300]
        _apply_window(logs, window)
        evidence.services[svc] = logs
    _note_log_gaps(evidence)
    return evidence


def log_evidence_from_text(logs: Mapping[str, str], window: LogWindow | None = None) -> LogEvidence:
    """Wrap already-collected raw log text (e.g. tests or callers without Docker)."""
    window = window or LogWindow(None, None, "unavailable")
    evidence = LogEvidence(window=window, services={},
                           collected_at=datetime.now(timezone.utc).isoformat())
    if not window.applied:
        evidence.limitations.append(
            "Logs were supplied without an experiment window and may include unrelated events.")
    for svc, text in logs.items():
        sl = ServiceLogs(service=svc, lines=parse_log_text(svc, text))
        _apply_window(sl, window)
        evidence.services[svc] = sl
    _note_log_gaps(evidence)
    return evidence


# ── Persistence of collected logs (saved by the executor, loaded for analysis) ──

SAVED_EVIDENCE_VERSION = "1.0"
SAVED_LINES_PER_SERVICE = 4000    # keeps run files bounded; truncation is recorded


def log_evidence_to_dict(evidence: LogEvidence,
                         max_lines: int = SAVED_LINES_PER_SERVICE) -> dict[str, Any]:
    """JSON-safe snapshot of collected logs, stored with the experiment's run record."""
    services: dict[str, Any] = {}
    limitations = list(evidence.limitations)
    for svc, logs in evidence.services.items():
        lines = logs.lines
        dropped = 0
        if len(lines) > max_lines:
            # Keep the start (fault onset) and the end (recovery) of the window.
            head, tail = max_lines // 2, max_lines - max_lines // 2
            dropped = len(lines) - max_lines
            lines = lines[:head] + lines[-tail:]
            limitations.append(
                f"{svc}: {dropped} log line(s) from the middle of the experiment window were "
                f"not saved (limit {max_lines} lines per service).")
        services[svc] = {
            "status": logs.status,
            "error": logs.error,
            "lines_outside_window": logs.lines_outside_window,
            "lines_not_saved": dropped,
            "lines": [[iso(ln.timestamp), ln.text] for ln in lines],
        }
    return {
        "version": SAVED_EVIDENCE_VERSION,
        "collected_at": evidence.collected_at,
        "window": evidence.window.public(),
        "services": services,
        "limitations": limitations,
    }


def log_evidence_from_dict(data: Mapping[str, Any]) -> LogEvidence:
    """Rebuild :class:`LogEvidence` from :func:`log_evidence_to_dict` output (no Docker access)."""
    w = data.get("window") or {}
    window = LogWindow(parse_timestamp(w.get("since")), parse_timestamp(w.get("until")),
                       w.get("basis") or "unavailable",
                       float(w.get("padding_seconds") or WINDOW_PADDING_SECONDS))
    services: dict[str, ServiceLogs] = {}
    for svc, s in (data.get("services") or {}).items():
        services[svc] = ServiceLogs(
            service=svc, status=s.get("status") or "ok", error=s.get("error"),
            lines_outside_window=int(s.get("lines_outside_window") or 0),
            lines=[LogLine(svc, parse_timestamp(ts), str(text)) for ts, text in s.get("lines") or []],
        )
    return LogEvidence(window=window, services=services,
                       limitations=list(data.get("limitations") or []),
                       collected_at=data.get("collected_at") or "")


def saved_evidence_overview(data: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the dashboard shows about saved evidence (counts only, no log text)."""
    if not data:
        return {"saved": False}
    return {
        "saved": True,
        "collected_at": data.get("collected_at"),
        "window": data.get("window"),
        "services": {svc: {"status": s.get("status"), "lines": len(s.get("lines") or [])}
                     for svc, s in (data.get("services") or {}).items()},
        "limitations": list(data.get("limitations") or []),
    }


def _apply_window(logs: ServiceLogs, window: LogWindow) -> None:
    """Second, in-process filter on Docker's timestamps (guards against --since/--until drift)."""
    if window.applied:
        kept = [ln for ln in logs.lines if ln.timestamp is not None and window.contains(ln.timestamp)]
        logs.lines_outside_window = len(logs.lines) - len(kept)
        logs.lines = kept
    if logs.status == "ok" and not logs.lines:
        logs.status = "empty"


def _note_log_gaps(evidence: LogEvidence) -> None:
    failed = [s for s, v in evidence.services.items() if v.status == "error"]
    empty = [s for s, v in evidence.services.items() if v.status == "empty"]
    if failed:
        evidence.limitations.append(
            "Logs could not be collected for: " + ", ".join(
                f"{s} ({evidence.services[s].error})" for s in failed) + ".")
    if empty and evidence.window.applied:
        evidence.limitations.append(
            "No log lines inside the experiment window for: " + ", ".join(empty)
            + " (the service logged nothing, or its logs were rotated / the container was "
              "recreated since the experiment).")


# ── Classification & prioritised selection ───────────────────

_LEVEL_ERROR = re.compile(r"\b(ERROR|CRITICAL|FATAL)\b|\"level\":\s*\"(error|fatal)\"", re.IGNORECASE)
_HTTP_5XX = re.compile(r"\"\s+5\d\d\b|\bHTTP\s+5\d\d\b|\bstatus[=:]\s*5\d\d\b")
_EXCEPTION = re.compile(r"Traceback|\b\w+(Error|Exception)\b|^\s+File \"|\braise\b")
_BREAKER = re.compile(r"circuit[ _-]?breaker|\bCB\[\w+\]|\bHALF_OPEN\b", re.IGNORECASE)
_CONN_FAIL = re.compile(
    r"connect call failed|connection refused|could not connect|terminating connection|"
    r"connection reset|closed network connection|unexpected eof|broken pipe|timeout reading|"
    r"connection closed|connectionerror|timed out|no route to host|source terminated|"
    r"error .*connecting|unavailable", re.IGNORECASE)
_PG = re.compile(r"postgres|\bpg\b|asyncpg|psycopg|:?\b1?5432\b", re.IGNORECASE)
_REDIS = re.compile(r"redis|:?\b1?6379\b", re.IGNORECASE)
_TOXI_EVENT = re.compile(
    r"added toxic|removed toxic|terminated proxy|started proxy|source terminated|"
    r"proxyupdate|toxic|accepted client|client connected|proxy (en|dis)abled", re.IGNORECASE)
_RECOVERY = re.compile(
    r"recovered|→ CLOSED|-> CLOSED|reconnect|ready to accept connections|back online|"
    r"started proxy|connection restored", re.IGNORECASE)
_BREAKER_TRANSITION = re.compile(r"CB\[(\w+)\]:\s*([A-Z_]+)\s*(?:→|->)\s*([A-Z_]+)")


def classify_line(service: str, text: str) -> str:
    """Most important category a log line belongs to."""
    matches: list[str] = []
    is_api = service == "api"
    if is_api and (_LEVEL_ERROR.search(text) or _HTTP_5XX.search(text)):
        matches.append("api_error")
    if _EXCEPTION.search(text):
        matches.append("exception")
    if _BREAKER.search(text):
        matches.append("circuit_breaker")
    if _CONN_FAIL.search(text):
        if service in ("postgres", "toxiproxy-db") or _PG.search(text):
            matches.append("db_connection")
        if service in ("redis", "toxiproxy-redis") or _REDIS.search(text):
            matches.append("redis_connection")
    if service.startswith("toxiproxy") and _TOXI_EVENT.search(text):
        matches.append("toxiproxy_event")
    if _RECOVERY.search(text):
        matches.append("recovery")
    if not is_api and _LEVEL_ERROR.search(text) and not matches:
        matches.append("exception")
    return min(matches, key=CATEGORY_PRIORITY.__getitem__) if matches else "info"


_NORMALISE = [
    (re.compile(r"^\d{4}-\d{2}-\d{2}[ T][\d:,.]+\s*"), ""),           # inner app timestamp
    (re.compile(r"\"time\":\"[^\"]*\""), "\"time\":#"),
    (re.compile(r"\"request_id\":\"[^\"]*\""), "\"request_id\":#"),
    (re.compile(r"\b[a-z]+probe-[\w-]+"), "<probe-key>"),  # probe keys (any prefix version)
    (re.compile(r"probe-[0-9a-f]{8}[\w-]*"), "<value>"),
    (re.compile(r"\b\d+(\.\d+)?\b"), "#"),
]


def _normalise(text: str) -> str:
    for pattern, repl in _NORMALISE:
        text = pattern.sub(repl, text)
    return text


def _compact(text: str) -> str:
    """Render Toxiproxy's JSON log lines compactly; cap length."""
    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if isinstance(data, dict):
            parts = [f"{k}={data[k]}" for k in ("level", "name", "message", "error", "toxic",
                                                 "type", "upstream") if data.get(k)]
            if parts:
                stripped = " ".join(parts)
    return stripped if len(stripped) <= MAX_ENTRY_CHARS else stripped[:MAX_ENTRY_CHARS - 1] + "…"


@dataclass
class _Group:
    service: str
    category: str
    first: LogLine
    last_ts: datetime | None
    count: int = 1

    @property
    def priority(self) -> int:
        return CATEGORY_PRIORITY[self.category]

    def render(self) -> str:
        ts = iso(self.first.timestamp) or "no-timestamp"
        text = f"{ts} [{self.category}] {_compact(self.first.text)}"
        if self.count > 1:
            text += f" (x{self.count}, last {iso(self.last_ts) or '?'})"
        return text


def _groups(logs: ServiceLogs) -> list[_Group]:
    by_key: dict[tuple[str, str], _Group] = {}
    for ln in logs.lines:
        cat = classify_line(logs.service, ln.text)
        key = (cat, _normalise(ln.text))
        g = by_key.get(key)
        if g:
            g.count += 1
            g.last_ts = ln.timestamp or g.last_ts
        else:
            by_key[key] = _Group(logs.service, cat, ln, ln.timestamp)
    return list(by_key.values())


def select_log_entries(evidence: LogEvidence, budget_chars: int = LOG_BUDGET_CHARS,
                       ) -> dict[str, dict[str, Any]]:
    """Prioritised, fair selection of log lines across services within a character budget.

    Pass 1 walks the priorities in order and, for each one, takes groups from the
    services round-robin (at most MAX_GROUPS_PER_CATEGORY per service & category),
    so a noisy service cannot crowd out another service's errors. Pass 2 spends
    any remaining budget on what is left, most important first. Repeated lines
    are collapsed into one entry with a count.
    """
    groups = {svc: sorted(_groups(sl), key=lambda g: (g.priority, g.first.timestamp or datetime.min.replace(tzinfo=timezone.utc)))
              for svc, sl in evidence.services.items()}
    chosen: dict[str, list[_Group]] = {svc: [] for svc in groups}
    used = 0
    taken: set[int] = set()

    def take(g: _Group) -> bool:
        nonlocal used
        cost = len(g.render()) + 1
        if used + cost > budget_chars:
            return False
        used += cost
        taken.add(id(g))
        chosen[g.service].append(g)
        return True

    exhausted = False
    for prio in sorted(set(CATEGORY_PRIORITY.values())):
        queues = {svc: [g for g in gs if g.priority == prio][:MAX_GROUPS_PER_CATEGORY]
                  for svc, gs in groups.items()}
        while not exhausted and any(queues.values()):
            for svc in list(queues):
                if queues[svc]:
                    if not take(queues[svc].pop(0)):
                        exhausted = True
                        break
        if exhausted:
            break
    if not exhausted:
        rest = sorted((g for gs in groups.values() for g in gs if id(g) not in taken),
                      key=lambda g: g.priority)
        for g in rest:
            if not take(g):
                break

    out: dict[str, dict[str, Any]] = {}
    for svc, sl in evidence.services.items():
        picked = sorted(chosen.get(svc, []), key=lambda g: g.first.timestamp or datetime.min.replace(tzinfo=timezone.utc))
        all_groups = groups.get(svc, [])
        categories: dict[str, int] = {}
        for g in all_groups:
            categories[g.category] = categories.get(g.category, 0) + g.count
        represented = sum(g.count for g in picked)
        out[svc] = {
            "status": sl.status,
            "error": sl.error,
            "lines_in_window": len(sl.lines),
            "lines_outside_window_discarded": sl.lines_outside_window,
            "line_categories": categories,
            "entries_selected": len(picked),
            "lines_represented": represented,
            "lines_omitted": len(sl.lines) - represented,
            "entries": [g.render() for g in picked],
        }
    return out


def breaker_transitions_from_logs(evidence: LogEvidence) -> list[dict[str, Any]]:
    out = []
    for sl in evidence.services.values():
        for ln in sl.lines:
            m = _BREAKER_TRANSITION.search(ln.text)
            if m:
                out.append({"timestamp": iso(ln.timestamp), "source": f"{sl.service} log",
                            "breaker": m.group(1), "from": m.group(2), "to": m.group(3)})
    return sorted(out, key=lambda t: t["timestamp"] or "")


# ── Structured evidence payload ──────────────────────────────

def _breaker_states(checks: Any) -> dict[str, Any]:
    if not isinstance(checks, Mapping):
        return {}
    return {k[3:]: v for k, v in checks.items() if k.startswith("cb_") and isinstance(v, Mapping)}


def health_evidence(result: Mapping[str, Any]) -> dict[str, Any]:
    pre = result.get("baseline_health") if isinstance(result.get("baseline_health"), Mapping) else None
    post = result.get("health_response") if isinstance(result.get("health_response"), Mapping) else {}
    pre_body = (pre or {}).get("body") if isinstance((pre or {}).get("body"), Mapping) else {}
    return {
        "pre_flight": None if pre is None else {
            "checked_at": pre.get("checked_at"), "status": pre.get("status"),
            "ready": pre.get("ready"), "open_circuit_breakers": pre.get("open_circuit_breakers"),
            "checks": pre_body.get("checks"),
        },
        "post_fault": {
            "note": "taken at the end of the during-fault stage, before the fault was removed",
            "observed_status": result.get("status"),
            "body": dict(post),
        },
    }


def circuit_breaker_evidence(result: Mapping[str, Any], logs: LogEvidence | None,
                             probe_errors: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    pre = result.get("baseline_health") if isinstance(result.get("baseline_health"), Mapping) else {}
    pre_checks = ((pre or {}).get("body") or {}).get("checks") if isinstance((pre or {}).get("body"), Mapping) else None
    for name, state in _breaker_states(pre_checks).items():
        out.append({"timestamp": pre.get("checked_at"), "source": "pre-flight health check",
                    "breaker": name, "state": state.get("state"),
                    "failure_count": state.get("failure_count")})
    post = result.get("health_response") if isinstance(result.get("health_response"), Mapping) else {}
    for name, state in _breaker_states(post.get("checks")).items():
        out.append({"timestamp": None, "source": "post-fault health check (time not recorded)",
                    "breaker": name, "state": state.get("state"),
                    "failure_count": state.get("failure_count")})
    if logs is not None:
        out += breaker_transitions_from_logs(logs)
    for stage, groups in probe_errors.items():
        for g in groups or []:
            if "circuit breaker" in str(g.get("error") or "").lower():
                out.append({"timestamp": None, "source": f"probe errors ({stage})",
                            "breaker": None, "state": "fast-fail responses observed",
                            "count": g.get("count"), "error": g.get("error")})
    return out


def fault_configuration(experiment: Any) -> dict[str, Any]:
    params = {}
    for name in ("latency_ms", "jitter_ms", "rate_kb", "timeout_ms", "average_size",
                 "size_variation", "delay_us"):
        value = getattr(experiment, name, None)
        if value is not None:
            params[name] = value
    return {"parameters": params if params else "none (full partition)",
            "duration_seconds": getattr(experiment, "duration_seconds", None)}


def build_evidence(
    experiment: Any,
    result: Mapping[str, Any],
    *,
    metrics: Mapping[str, Any] | None,
    resilience: Mapping[str, Any] | None,
    probe_errors: Mapping[str, Any],
    logs: LogEvidence | None,
) -> dict[str, Any]:
    """The structured evidence object passed to the LLM (deterministic)."""
    timeline = build_timeline(result)
    service_logs = select_log_entries(logs) if logs is not None else {}
    limitations = list(timeline["limitations"]) + (list(logs.limitations) if logs else
                                                   ["No service logs were collected."])
    if metrics is None:
        limitations.append("Performance metrics are unavailable for this experiment.")
    if resilience is None:
        limitations.append("The deterministic resilience assessment is unavailable.")
    if not isinstance(result.get("baseline_health"), Mapping):
        limitations.append("No pre-flight health snapshot was recorded.")
    stages = metrics or {}
    return {
        "evidence_schema_version": EVIDENCE_SCHEMA_VERSION,
        "experiment_id": getattr(experiment, "experiment_id", result.get("experiment_id")),
        "target_service": getattr(experiment, "target_service", result.get("target_service")),
        "fault_type": getattr(getattr(experiment, "fault_type", None), "value",
                              result.get("fault_type")),
        "fault_configuration": fault_configuration(experiment),
        "rationale": getattr(experiment, "rationale", None),
        "execution": {
            "inject_ok": result.get("inject_ok"), "cleanup_ok": result.get("cleanup_ok"),
            "cleanup_method": result.get("cleanup_method"),
            "cleanup_verified": result.get("cleanup_verified"),
            "error": result.get("error"), "preflight_warning": result.get("preflight_warning"),
            "actual_duration_seconds": result.get("actual_duration_seconds"),
        },
        "timeline": timeline["events"],
        "metrics": {
            "baseline": stages.get("baseline"),
            "during_fault": stages.get("during_fault"),
            "recovery": stages.get("recovery"),
            "comparison": {k: v for k, v in stages.items()
                           if k not in ("baseline", "during_fault", "recovery")},
        },
        "health_checks": health_evidence(result),
        "circuit_breaker_transitions": circuit_breaker_evidence(result, logs, probe_errors),
        "probe_errors": dict(probe_errors),
        "service_logs": {
            "window": logs.window.public() if logs else None,
            "selection": ("prioritised per service: api_error > exception > circuit_breaker > "
                          "db_connection > redis_connection > toxiproxy_event > recovery > info; "
                          "repeated lines collapsed with counts"),
            "services": service_logs,
        },
        "resilience_assessment": resilience,
        "evidence_limitations": limitations,
    }


def evidence_summary(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Compact, persistable description of the evidence (no log text)."""
    logs = evidence.get("service_logs") or {}
    return {
        "evidence_schema_version": evidence.get("evidence_schema_version"),
        "log_window": logs.get("window"),
        "timeline": evidence.get("timeline"),
        "services": {svc: {k: v for k, v in info.items() if k != "entries"}
                     for svc, info in (logs.get("services") or {}).items()},
        "circuit_breaker_transitions": evidence.get("circuit_breaker_transitions"),
        "limitations": evidence.get("evidence_limitations"),
    }
