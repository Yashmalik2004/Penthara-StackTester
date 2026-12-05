# 1. StackTester

**AI-assisted infrastructure resilience testing for Docker Compose microservices.** Plan experiments, inject network faults, measure application behavior, and generate evidence-based root-cause reports.

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)](https://www.python.org/)
[![LangGraph](https://img.shields.io/badge/orchestration-LangGraph-6f42c1)](https://www.langchain.com/langgraph)
[![Toxiproxy](https://img.shields.io/badge/faults-Toxiproxy-orange)](https://github.com/Shopify/toxiproxy)
[![GitHub repository](https://img.shields.io/badge/GitHub-Penthara--StackTester-181717?logo=github)](https://github.com/Yashmalik2004/Penthara-StackTester)

**Repository:** [github.com/Yashmalik2004/Penthara-StackTester](https://github.com/Yashmalik2004/Penthara-StackTester) · **Status:** local prototype

---

## 2. Overview

Distributed applications can remain technically healthy while slow or unavailable dependencies cause user-facing latency and errors. Reproducing those failures by hand is repetitive, and without consistent observations it is hard to distinguish the impact of a fault from normal variation.

StackTester is an AI-powered infrastructure resilience testing platform for Docker Compose stacks. Its Resilience Planning Agent inspects Compose services and dependencies and proposes structured experiments. A deterministic executor applies network faults through Toxiproxy, actively probes the application before, during, and after each fault, and records health and recovery evidence. Python modules calculate performance metrics and resilience scores. The Resilience Analysis Agent uses those observations, metrics, health checks, and recent logs to produce an RCA report.

The LLMs assist with experiment planning and explanatory analysis. Fault injection, observation, metric calculation, and scoring are implemented as deterministic Python logic. This repository is a local prototype, not a production deployment or a validated industry scoring standard.

## 3. Key Features

### AI-powered experiment planning
- Parses Docker Compose service definitions and builds service-role and dependency context.
- Uses LangGraph and OpenAI structured output to generate a Pydantic-validated `ResilienceTestPlan` with rationale, expected impact, risk, and rollback fields.
- Supports latency, partition, bandwidth, timeout, and slicer faults.
- Gives the LLM a description of how each fault behaves in this stack, then runs a deterministic review that adds warnings (never changes values) when a hypothesis contradicts those semantics, for example "cache misses" from a bandwidth limit.

### Automated fault injection
- Controls Toxiproxy sidecars for Redis and PostgreSQL.
- Adds and removes toxics for supported fault types; a partition disables and then re-enables its proxy.
- Names every toxic it creates `stacktester-<experiment_id>-<nonce>` and never modifies toxics without that prefix.
- Attempts cleanup in a `finally` block, including when observation fails, then re-reads Toxiproxy to verify it. If verification fails it escalates: it force-removes StackTester toxics, then resets the instance, but only when the instance has no unrelated toxics and no proxies disabled by someone else. Otherwise it reports the cleanup as failed.
- After the last experiment, sweeps every Toxiproxy instance for leftover StackTester toxics and proxies this run disabled, and records a `cleanup_audit` in the report.

### Application probing
- Runs real `PUT` and `GET` requests through the application for Redis and PostgreSQL.
- Uses one unique key per experiment and records individual request outcomes, timestamps, status codes, and client-side latency.
- Captures connection, timeout, HTTP, and invalid-response failures as observations.

### Performance monitoring
- Collects three baseline cycles, probes sequentially every two seconds during the fault (capping in-flight request timeouts at the fault deadline), then observes recovery for up to 30 seconds after cleanup until two consecutive healthy cycles confirm it.
- Waits a cooldown (20 seconds by default) after each fault and checks application readiness (no open circuit breaker) before the next experiment's baseline.
- Uses 4 KB probe values for bandwidth experiments in every stage, so a KB/s limit is measurable.
- Calculates average, nearest-rank P95, and maximum client latency; application-reported latency; request counts; and success/error rates.
- Measures latency change and time to the first qualifying recovery cycle.

### Resilience assessment
- Scores availability, performance, recovery, and fault containment on a deterministic 0-100 scale.
- Includes evidence, unavailable-dimension reasons, warnings, and classification overrides in each assessment.

### AI-powered root cause analysis
- Supplies the experiment, structured metrics, grouped probe errors, health response, resilience assessment, and the experiment-window Docker Compose logs saved at execution time to the Resilience Analysis Agent, only when the user starts the analysis.
- Generates an RCA report with observed facts, supported conclusions, hypotheses, severity, confidence, and recommendations.
- Inserts the performance and resilience tables from Python-calculated values; the surrounding narrative is LLM-generated and should be reviewed.

## 4. Architecture

StackTester has two independent LLM agents, the Resilience Planning Agent and the Resilience Analysis Agent. Between them, the Resilience Test Executor is deterministic infrastructure orchestration, not a third AI agent. Agent 1 plans, the executor tests, and Agent 2 analyses only when the user explicitly asks it to: the executor saves each experiment's evidence and never starts an analysis. Applying faults, probing, computing metrics, and scoring do not use an LLM.

### Resilience Planning Agent

The Resilience Planning Agent parses a Compose document, summarizes service roles and dependency edges, and asks an LLM for a structured experiment plan. It uses `gpt-4o-mini` by default.

### Resilience Test Executor

The Resilience Test Executor (`stacktester/executor.py`) runs an approved resilience test plan: pre-flight checks, baseline probes, fault injection through Toxiproxy, during-fault probes, cleanup, recovery observation and scoring. After each experiment it saves the evidence (the result plus the service logs for the experiment's own time window, read with `docker compose logs`) with the run, then marks the experiment as awaiting analysis. It never calls an LLM.

### Resilience Analysis Agent

The Resilience Analysis Agent receives a structured evidence package for one experiment: the experiment timeline, metrics per stage, health checks, circuit-breaker evidence, grouped probe errors, the deterministic resilience assessment, and service logs restricted to the experiment's own time window (`docker compose logs --since/--until`, prioritised per service so errors from every service are kept). It makes one LLM call (prompt version 2.1) and produces an evidence-guided Markdown RCA. Python replaces the report's numeric tables with the values calculated by the metrics and scoring modules.

After generation, a rule-based validator (no extra LLM call) checks the narrative against the evidence: experiment ID, target, fault type, classification, scores, recovery status, success/error rates, unsupported numbers, unsupported service-failure claims and required sections. The result is `passed`, `passed_with_warnings` or `failed`; the text is never rewritten to hide a contradiction. Each RCA stores its provenance (provider, model, temperature, prompt version, duration, token usage and response ID when the provider returns them, source and validation status), shown in the dashboard's Analyzer information panel. Reports generated before this are shown as legacy reports without metadata. New report files never overwrite an existing file with the same experiment ID.

```mermaid
flowchart LR
    Compose[docker-compose.yml] --> Parser[Compose parser]
    Parser --> Graph[Services and dependency graph]
    Graph --> Planner[Resilience Planning Agent<br/>LangGraph + LLM]
    Planner --> Plan[Validated ResilienceTestPlan]

    Plan --> Baseline[Baseline PUT/GET probes]
    Baseline --> Fault[Inject Toxiproxy fault]
    Fault --> During[During-fault probes<br/>and health check]
    During --> Cleanup[Remove toxic or re-enable proxy<br/>and verify]
    Cleanup --> Recovery[Recovery window<br/>PUT/GET probes]
    Recovery --> Metrics[Deterministic metrics]
    Metrics --> Score[Deterministic resilience score]
    Score --> Evidence[Saved evidence<br/>metrics + observations + health + logs]
    Evidence -. user clicks Start Analysis .-> Analyzer[Resilience Analysis Agent<br/>LLM RCA]
    Analyzer --> Report[Markdown RCA report]

    subgraph LocalStack[Docker Compose test stack]
        API[FastAPI :8081]
        RedisProxy[Toxiproxy Redis API :8474]
        DbProxy[Toxiproxy PostgreSQL API :8475]
        Redis[(Redis 7)]
        Postgres[(PostgreSQL 16)]
        API --> RedisProxy --> Redis
        API --> DbProxy --> Postgres
    end

    Fault -. controls .-> RedisProxy
    Fault -. controls .-> DbProxy
    Baseline -. probes .-> API
    During -. probes .-> API
    Recovery -. probes .-> API
```

The local FastAPI test service exposes `GET /health`, `PUT`/`GET /kv/{key}` for Redis, and `PUT`/`GET /db/{key}` for PostgreSQL. It includes per-dependency retries, timeouts, connection-pool settings, and circuit breakers. Successful operations return server-measured `latency_ms`, separate from client-observed latency.

## 5. Experiment Workflow

For each experiment in the plan's `execution_order`, the implementation performs:

1. Parse the Docker Compose YAML.
2. Identify services, roles, and dependency relationships.
3. Generate a structured experiment plan with the Resilience Planning Agent.
4. Pre-flight: wait out the cooldown since the previous fault's cleanup, remove leftover StackTester toxics on the target, and wait (up to 30 seconds) until `/health` is healthy with no open circuit breaker. The snapshot is stored as `baseline_health`. On timeout the experiment still runs, with a `preflight_warning`.
5. Collect three baseline PUT/GET probe cycles for supported targets.
6. Inject the toxic, or disable the proxy for a partition.
7. Probe sequentially every two seconds while the fault is active. Request timeouts are capped at the fault deadline, so the fault is removed on schedule. Requests cut short this way are flagged `deadline_limited` and excluded from metrics.
8. Check application health before removing the fault.
9. Attempt fault cleanup in a `finally` block, verify it against Toxiproxy, and escalate if needed (`cleanup_method`: `normal`, `forced`, `reset` or `failed`).
10. Observe recovery when injection succeeded: probe every two seconds until two consecutive healthy cycles, or until the 30-second window ends. The window is longer than the demo API's 15-second circuit-breaker timeout.
11. Calculate stage metrics and recovery status/time.
12. Assess resilience from the collected measurements and health data.
13. Save the evidence: the experiment's service logs for its own time window (`docker compose logs --since/--until`), stored with the result.
14. Mark the experiment as completed and awaiting analysis. The Resilience Analysis Agent runs later, only when the user clicks **Start Analysis** (or passes `--analyze` on the CLI). It loads the saved evidence; it never re-runs the experiment or injects a fault.

After the last experiment, a final sweep verifies every Toxiproxy instance (`cleanup_audit` in the report). If injection fails, during-fault and recovery observations are skipped, cleanup is still attempted, and the assessment is `NOT_APPLICABLE`. Active application probes currently support only Redis and PostgreSQL; other fault targets are not actively probed.

## 6. Resilience Assessment

The rules are implemented in `stacktester/resilience.py`. They are configurable initial project rules, not universal industry standards.

| Dimension | Weight | Primary evidence |
|---|---:|---|
| Availability | 40% | During-fault request success rate, adjusted for health-check status. |
| Performance | 30% | Average client-side latency increase against baseline. |
| Recovery | 20% | Recovery status and elapsed time after cleanup. |
| Fault containment | 10% | Health of non-targeted known dependencies when target impact is measurable. |

Availability scores are 100 at 100% success, 80 at 95% or above, 60 at 80% or above, 30 at 50% or above, and 0 below 50%. A degraded health check subtracts 10 points; a failed or unreachable health endpoint caps the score at 30.

Performance bands score 100 for latency increases up to 10%, 90 up to 25%, 75 up to 50%, 60 up to 100%, 40 up to 200%, 20 up to 500%, and 0 above 500%. When baseline and during-fault stages each have at least 20 latency samples, the performance score combines the average band (70%) and P95 band (30%); otherwise P95 is not used in scoring.

Recovery scores 100 within 1 second, 80 within 5 seconds, 60 within 15 seconds, and 30 above 15 seconds. `recovery_timeout` scores 30: requests were succeeding again, but latency had not returned to within 1.5x baseline when the recovery window ended. `not_recovered` scores 0: requests were still failing when the window ended. Unknown recovery or failed cleanup makes the dimension unavailable. Containment scores 100 if no unrelated dependency is impacted, 50 if one is impacted, and 0 if two or more are impacted; it is unavailable without per-dependency health data and measurable impact on the target. A dependency already impaired in the pre-flight `baseline_health` snapshot is marked `pre_existing` and not counted as impact of the fault.

Methodology version `1.1` added `recovery_timeout`, the recovery window and the pre-existing-impairment rule. Stored assessments are never recalculated, and results without the new fields score exactly as under `1.0`.

The overall score is the weighted mean of available dimensions, re-normalized by the weights included. Classifications are `RESILIENT` at 85-100, `PARTIALLY_RESILIENT` at 60-84.99, and `NON_RESILIENT` below 60. `INCONCLUSIVE` means required availability or performance evidence is missing; `NOT_APPLICABLE` means fault injection failed. A complete outage is always `NON_RESILIENT`. A nominally `RESILIENT` result is capped at `PARTIALLY_RESILIENT` if recovery was not demonstrated, cleanup failed, or during-fault success was below 50%. The health-check `status` remains separate from the resilience classification.

## 7. Technology Stack

| Area | Technologies |
|---|---|
| Backend | Python 3.11+, FastAPI, Uvicorn, Pydantic v2, pydantic-settings, httpx, PyYAML, tenacity, asyncpg, Redis asyncio client |
| AI and agent orchestration | LangGraph, LangChain Core, LangChain OpenAI, OpenAI API |
| Infrastructure | Docker, Docker Compose v2, Toxiproxy 2.9 |
| Databases | Redis 7, PostgreSQL 16 |
| Testing | pytest, pytest-asyncio, `httpx.MockTransport` |
| Inherited Kubernetes assets | kopf, Kubernetes Python client, Helm, Prometheus client |

## 8. Project Structure

```text
.
├── api/                      # FastAPI test service and container build
│   └── app/                  # Endpoints, settings, circuit breaker
├── stacktester/              # Python package
│   ├── planner.py            # Resilience Planning Agent graph
│   ├── compose_parser.py     # Compose services and dependency graph
│   ├── models.py             # Plan, experiment, service, and fault models
│   ├── executor.py           # Fault execution, observations, orchestration
│   ├── probe.py              # Active application PUT/GET probes
│   ├── metrics.py            # Stage metrics and recovery calculations
│   ├── resilience.py         # Deterministic scoring and classification
│   ├── analyzer.py           # Resilience Analysis Agent and RCA report generation
│   ├── consolidated_analysis.py # Same agent: consolidated multi-experiment report
│   ├── client.py             # Toxiproxy REST client
│   ├── scenarios.py          # Scripted fault scenarios
│   └── server/               # Dashboard control-plane API (FastAPI)
├── frontend/                 # Web dashboard (React, Vite, TypeScript, Tailwind)
├── examples/                 # Example experiment plans
├── operator/                 # Inherited Kubernetes operator, CRD, Helm chart
├── tests/                    # Probe, executor, metrics, analyzer, resilience, server
├── toxiproxy/                # Redis and PostgreSQL proxy definitions
├── docker-compose.yml        # Local API, Redis, PostgreSQL, Toxiproxy stack
├── run_planner.py            # Planner CLI
├── run_executor.py           # Execute-plan CLI
├── demo.py                   # Scripted scenarios that do not need the Planner LLM
└── pyproject.toml            # Package, dependencies, and pytest configuration
```

## 9. Prerequisites

- Windows 10/11 with PowerShell
- Python 3.11 or newer
- Docker Desktop with Docker Compose v2
- Git
- An OpenAI API key for plan generation and RCA narrative generation

Deterministic fault execution, probing, metrics, and scoring do not require the API key. The Planner needs the LLM to generate a plan. The Executor catches Analyzer failures and records an `Analysis failed: ...` result while preserving experiment results.

## 10. Installation and Setup

Run from PowerShell:

```powershell
git clone https://github.com/Yashmalik2004/Penthara-StackTester.git
Set-Location Penthara-StackTester

python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"

# Set for this PowerShell session only. Never commit an API key.
$env:OPENAI_API_KEY = "YOUR_OPENAI_API_KEY"

docker compose up -d --build
docker compose ps
Invoke-RestMethod http://localhost:8081/health
Invoke-RestMethod http://localhost:8474/proxies
Invoke-RestMethod http://localhost:8475/proxies
```

The API is exposed at `http://localhost:8081`; Toxiproxy control APIs are exposed at `http://localhost:8474` for Redis and `http://localhost:8475` for PostgreSQL. The health endpoint should report Redis and PostgreSQL as `ok` when the stack is healthy.

The API reads settings from environment variables, including `REDIS_HOST`, `REDIS_PORT`, `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`, `PG_POOL_MIN`, `PG_POOL_MAX`, `PG_COMMAND_TIMEOUT`, `PG_CONNECT_TIMEOUT`, `REDIS_SOCKET_TIMEOUT`, `REDIS_SOCKET_CONNECT_TIMEOUT`, `REDIS_RETRY_ON_TIMEOUT`, `RETRY_ATTEMPTS`, `RETRY_MIN_WAIT`, `RETRY_MAX_WAIT`, `CB_FAILURE_THRESHOLD`, and `CB_RECOVERY_TIMEOUT`. Compose supplies the container-network settings. `OPENAI_API_KEY` is consumed by the LLM client libraries.

The Compose file uses the development PostgreSQL credentials `chaos`/`chaos`; these are local test values, not production credentials. If PowerShell blocks activation, use the venv's Python executable directly or adjust execution policy only if appropriate for your machine. Stop services with `docker compose down`; add `-v` only when intentionally deleting local database volumes.

## 11. Running StackTester

### Start the local application

```powershell
docker compose up -d --build
```

### Run the Resilience Planning Agent

With `OPENAI_API_KEY` set:

```powershell
python run_planner.py
python run_planner.py path\to\docker-compose.yml
```

The default reads `docker-compose.yml`; both forms print a plan and write `resilience_test_plan.json` in the current directory. When no plan path is given, `run_executor.py` falls back to a plan file saved by an earlier version under its previous name if `resilience_test_plan.json` does not exist.

### Run experiments and the Resilience Analysis Agent

```powershell
python run_executor.py
```

Optional flags: `--cooldown SECONDS` (default 20), `--recovery-window SECONDS` (default 30), `--preflight-timeout SECONDS` (default 30) and `--bandwidth-payload BYTES` (default 4096, `0` to disable).

The executor reads `resilience_test_plan.json`, runs the experiments and saves each experiment's evidence. It does not start the Resilience Analysis Agent unless you pass `--analyze`, which analyses every executed experiment from its saved evidence after execution and the final cleanup verification have finished. Execution reports are written to `execution_report.json`; RCA Markdown is written under `reports/`.

### Run a custom experiment plan

```powershell
python run_executor.py examples\redis-latency-plan.json
python run_executor.py path\to\custom-plan.json
```

The executor uses the plan file's parent directory as the working directory for `docker compose logs`; keep the Compose file there when service-log collection is needed.

### Run the web dashboard

The dashboard has two parts: a control-plane API (`stacktester/server`) that calls the existing Planner, Executor, and Analyzer, and a React frontend. Node.js 20+ is required for the frontend.

Terminal 1, from the repository root (the analyzer writes RCA files to `.\reports`):

```powershell
python -m pip install -e ".[dev,dashboard]"
$env:OPENAI_API_KEY = "YOUR_OPENAI_API_KEY"   # optional: Planner and RCA only
uvicorn stacktester.server.main:app --port 8090
```

Terminal 2:

```powershell
Set-Location frontend
npm install
npm run dev
```

Open `http://localhost:5173`. Vite proxies `/api` to `http://127.0.0.1:8090` (override with `STACKTESTER_API_URL`). For a production build, run `npm run build` and serve it with `npm run preview`.

The dashboard provides an overview, the Planner and Analyzer agents, a single-experiment form, experiment history and detail pages, an RCA report browser, and an infrastructure view. Runs execute in a background thread through `build_executor_graph()`; only one run is allowed at a time. Dashboard plans and runs are stored as JSON under `data/` (git-ignored), so history survives restarts. The last CLI `execution_report.json` and existing `reports/*.md` files are shown read-only.

Analysis is explicit. On **AI Agents → Resilience Analysis Agent**, select an executed experiment and click **Start Analysis** (`POST /api/experiments/{id}/analyze`). Each experiment shows *Analysis not started*, *Analysis running*, *Analysis completed* or *Analysis failed* (`analysis_status`; `GET /api/experiments/{id}/analysis` returns the status, running job and result). While it runs, the page shows the stage the backend has actually reached (loading evidence, evaluating metrics, examining logs, generating the RCA, validating, saving). A second request while one is running is rejected with HTTP 409. A failed analysis can be retried with **Retry Analysis**; the experiment is not run again. Analysis cannot start while the executor is still running the experiment's plan. Experiments recorded before evidence was saved at execution time are analysed from logs read from Docker when the analysis starts, and the report's evidence limitations say so. Existing RCA reports are never regenerated automatically.

**Multi-experiment analysis.** On the same tab, tick *Do you want to select more than one experiment?* to select up to five executed experiments (running experiments and experiments that cannot be analysed are not selectable; experiments that already have an RCA are marked and, per experiment, either reused or explicitly regenerated). **Start Analysis for All Selected Experiments** (`POST /api/analysis-batches`) analyses them *one after another* with the same Resilience Analysis Agent, each from its own saved evidence and each saved as its own RCA. Only when every selected experiment has a successful RCA does the same agent and model write one **consolidated report** (14 sections) from the individual reports and compact per-experiment summaries (configuration, stage metrics, deterministic scores and classifications, evidence limitations) — never from raw logs. Experiment, availability/performance and report-reference tables are rendered by Python, no combined score is calculated, and the consolidated narrative is validated against the individual scores and classifications. Batch progress (per-experiment *Pending / Running / Completed / Failed*, `Progress: N / M`, and the current operation) is persisted in `data/batches/<batch_id>.json` (`GET /api/analysis-batches/{id}`), so it survives navigation and browser refresh. If an experiment fails, the others continue, successful reports are kept, and `POST /api/analysis-batches/{id}/retry` analyses only what did not succeed before consolidating. An experiment can be analysed by only one job at a time (HTTP 409 otherwise). Experiments are never re-run and no fault is injected.

Optional control-plane settings:

| Variable | Default |
|---|---|
| `STACKTESTER_API_BASE_URL` | `http://localhost:8081` |
| `STACKTESTER_HEALTHCHECK_URL` | `http://localhost:8081/health` |
| `STACKTESTER_TOXIPROXY_REDIS_URL` / `STACKTESTER_TOXIPROXY_POSTGRES_URL` | `http://localhost:8474` / `http://localhost:8475` |
| `STACKTESTER_DATA_DIR` | `<repo>/data` |
| `STACKTESTER_COMPOSE_PROJECT` | name from `docker-compose.yml` (set this if the stack was started under another project name) |
| `STACKTESTER_CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` |
| `STACKTESTER_COOLDOWN_SECONDS` | `20` |
| `STACKTESTER_RECOVERY_WINDOW_SECONDS` | `30` |
| `STACKTESTER_PREFLIGHT_TIMEOUT_SECONDS` | `30` |
| `STACKTESTER_BANDWIDTH_PAYLOAD_BYTES` | `4096` (maximum 8192) |
| `STACKTESTER_ANALYZER_PROVIDER` | `openai` (the only supported provider) |
| `STACKTESTER_ANALYZER_MODEL` | `gpt-4o-mini` |
| `STACKTESTER_ANALYZER_TEMPERATURE` | `0.3` (0.0 – 2.0) |
| `STACKTESTER_ANALYZER_TIMEOUT_SECONDS` | `120` (5 – 600, per LLM request) |

The Analyzer settings apply to every analysis (dashboard Start Analysis and `run_executor.py --analyze`) and are shown on the Settings page; changing them requires restarting the backend. Authentication uses `OPENAI_API_KEY`, which is never returned to the browser.

If the control-plane API stops while a run is in progress, its shutdown hook runs the same final Toxiproxy sweep and stores the audit on the run.

### Run scripted scenarios or tests

```powershell
python demo.py
pytest -q
```

`demo.py` uses the Toxiproxy client and predefined scenarios; it does not call the Resilience Planning Agent.

## 12. Example Experiment

[`examples/redis-latency-plan.json`](examples/redis-latency-plan.json) is a valid six-second Redis latency plan with 300 ms latency and 50 ms jitter. `target_service` is the Toxiproxy proxy name (`redis` or `postgres`), not the container name.

```json
{
  "summary": "Single Redis latency experiment for StackTester local validation.",
  "total_experiments": 1,
  "experiments": [
    {
      "experiment_id": "stacktester-redis-latency-01",
      "target_service": "redis",
      "fault_type": "latency",
      "duration_seconds": 6,
      "rationale": "Validate application performance under Redis network latency.",
      "expected_impact": "Increased Redis-dependent API response times.",
      "risk_level": "low",
      "rollback": "Remove the injected latency toxic.",
      "latency_ms": 300,
      "jitter_ms": 50
    }
  ],
  "execution_order": ["stacktester-redis-latency-01"],
  "warnings": []
}
```

Other supported fault-specific fields are `rate_kb` for bandwidth, `timeout_ms` for timeout, and `average_size`, `size_variation`, and `delay_us` for slicer. Partition disables the proxy and needs no toxic parameters.

## 13. Example Results

The following values come from one previously validated local Redis latency experiment. They are illustrative observations, not guaranteed benchmarks.

| Measure | Observed value |
|---|---:|
| Baseline average client latency | 17.85 ms |
| During-fault average client latency | 317.22 ms |
| Recovery average client latency | 11.39 ms |
| Latency increase | 1677.14% |
| During-fault success rate | 100% |
| Recovery time | 0.315 seconds |
| Resilience score | 70/100 |
| Classification | `PARTIALLY_RESILIENT` |

The requests succeeded, but the significant measured latency increase reduced the performance score. The health-check status and resilience classification are reported separately.

## 14. Reports

| Output | Location | Contents |
|---|---|---|
| Generated experiment plan | `resilience_test_plan.json` | Validated plan emitted by the Planner CLI. |
| Execution report | `execution_report.json` | Experiment status, health response, stage observations, injection/cleanup state, metrics, resilience assessment, and timings. |
| RCA report | `reports/stacktester_report_<experiment_id>.md` | Eleven-section report with measured tables and LLM narrative. |
| Consolidated report | `reports/stacktester_consolidated_<batch_id>.md` | Fourteen-section cross-experiment analysis from a multi-experiment analysis; individual reports are kept unchanged. |
| Analysis batch | `data/batches/<batch_id>.json` | Selected experiments, per-experiment status and report references, consolidated report, errors and timestamps. |

These are local generated outputs and are excluded from Git by `.gitignore`. The RCA narrative is generated by an LLM; review its prose even though numeric tables are rendered from Python-computed values.

## 15. Testing

Run the test suite from the repository root:

```powershell
pytest -q
```

The test suites cover probes (including deadlines and payload size), executor stage ordering, the recovery window, pre-flight and cooldown, cleanup verification and escalation, the final sweep, metrics, planner plan review, analyzer evidence handling, resilience scoring, and the dashboard control-plane API (validation, background jobs, persistence, report access, shutdown sweep). Tests are network-free: HTTP is mocked, health/Toxiproxy dependencies are stubbed (an autouse fixture blocks real Toxiproxy access), LLM responses are faked, and executor timing is controlled. They do not validate a live Docker deployment.

## 16. Limitations

- StackTester is a local prototype and has not been validated as a production service.
- The execution report's top-level `overall_status` is derived from health checks, not per-experiment resilience assessments. Use each result's `resilience_assessment` for scored classification.
- Three baseline cycles (and as few as three recovery cycles) are small samples. Recovery time is resolved to the two-second probe interval. P95 is not used for scoring unless baseline and during-fault stages each contain at least 20 latency samples.
- Fault containment relies on one health-check snapshot; non-targeted dependency request paths are not probed.
- The health check taken while the fault is active uses a 10-second timeout, so a fault can stay active up to that long past its configured duration.
- The dashboard's shutdown sweep runs on a graceful API stop; a hard kill of the process still leaves cleanup to the next run's pre-flight check or to a manual check.
- Active probes support only Redis and PostgreSQL. Other fault targets do not receive active application probes.
- Probe keys remain in the data stores because the demo API has no delete endpoint.
- RCA prose is LLM-generated and not independently verified. Collected Docker logs are recent lines, not filtered to the experiment time window.
- The inherited Kubernetes operator uses the `ResilienceTest` custom resource (`resilience.stacktester.io/v1alpha1`) and the `stacktester-operator` Helm chart. Custom resources created under the operator's previous API group are not migrated automatically and must be recreated.
- The inherited Kubernetes operator and Helm assets have not been revalidated after the probing, metrics, and scoring work. The operator does not pass `api_base_url` to the executor, so in-cluster probes would use the executor's localhost default.
- Scoring weights and thresholds are initial project rules. The default local database credentials are not production credentials.
- The dashboard has no authentication and is intended for local use only. Job progress and logs are held in memory; a run interrupted by an API restart is marked `interrupted` and its fault cleanup should be checked on the Infrastructure page. Execution stage tracking is derived from executor log messages.

## 17. Future Improvements

- Add authentication and multi-user access to the dashboard; allow editing planner-generated plans before approval.
- Base the execution summary on resilience classifications rather than health checks.
- Collect more probe samples for stronger P95 analysis and probe non-targeted dependencies for better containment evidence.
- Make the API base URL configurable through the CLI and Kubernetes operator, then revalidate the operator workflow.

## 18. Acknowledgements and Licensing

The original copyright and license text are preserved in [`LICENSE`](LICENSE). StackTester additions include the active-probing workflow, three-stage observations, metrics and resilience engines, evidence handling in RCA generation, and their associated tests. This attribution does not claim new authorship over inherited code.
