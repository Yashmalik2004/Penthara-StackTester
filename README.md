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

StackTester is an AI-powered infrastructure resilience and chaos-testing platform for Docker Compose stacks. Its Planner Agent inspects Compose services and dependencies and proposes structured experiments. A deterministic executor applies network faults through Toxiproxy, actively probes the application before, during, and after each fault, and records health and recovery evidence. Python modules calculate performance metrics and resilience scores. The Analyzer Agent uses those observations, metrics, health checks, and recent logs to produce an RCA report.

The LLMs assist with experiment planning and explanatory analysis. Fault injection, observation, metric calculation, and scoring are implemented as deterministic Python logic. This repository is a local prototype, not a production deployment or a validated industry scoring standard.

## 3. Key Features

### AI-powered experiment planning
- Parses Docker Compose service definitions and builds service-role and dependency context.
- Uses LangGraph and OpenAI structured output to generate a Pydantic-validated `ChaosPlan` with rationale, expected impact, risk, and rollback fields.
- Supports latency, partition, bandwidth, timeout, and slicer faults.

### Automated fault injection
- Controls Toxiproxy sidecars for Redis and PostgreSQL.
- Adds and removes toxics for supported fault types; a partition disables and then re-enables its proxy.
- Attempts cleanup in a `finally` block, including when observation fails.

### Application probing
- Runs real `PUT` and `GET` requests through the application for Redis and PostgreSQL.
- Uses one unique key per experiment and records individual request outcomes, timestamps, status codes, and client-side latency.
- Captures connection, timeout, HTTP, and invalid-response failures as observations.

### Performance monitoring
- Collects three baseline cycles, probes sequentially every two seconds during the fault, then collects three recovery cycles after cleanup.
- Calculates average, nearest-rank P95, and maximum client latency; application-reported latency; request counts; and success/error rates.
- Measures latency change and time to the first qualifying recovery cycle.

### Resilience assessment
- Scores availability, performance, recovery, and fault containment on a deterministic 0-100 scale.
- Includes evidence, unavailable-dimension reasons, warnings, and classification overrides in each assessment.

### AI-powered root cause analysis
- Supplies the experiment, structured metrics, grouped probe errors, health response, resilience assessment, and recent Docker Compose logs to the Analyzer Agent.
- Generates an RCA report with observed facts, supported conclusions, hypotheses, severity, confidence, and recommendations.
- Inserts the performance and resilience tables from Python-calculated values; the surrounding narrative is LLM-generated and should be reviewed.

## 4. Architecture

StackTester has two independent LLM agents. The executor is deterministic infrastructure orchestration, not a third AI agent. The execution graph invokes the Analyzer Agent after each experiment, but applying faults, probing, computing metrics, and scoring do not use an LLM.

### StackTester Planner Agent

The Planner Agent parses a Compose document, summarizes service roles and dependency edges, and asks an LLM for a structured experiment plan. It uses `gpt-4o-mini` by default.

### StackTester Analyzer Agent

The Analyzer Agent receives measured observations and metrics, health-check results, and collected service logs. It produces an evidence-guided Markdown RCA explaining performance degradation and recovery behavior. Python replaces the report's numeric tables with the values calculated by the metrics and scoring modules.

```mermaid
flowchart LR
    Compose[docker-compose.yml] --> Parser[Compose parser]
    Parser --> Graph[Services and dependency graph]
    Graph --> Planner[StackTester Planner Agent<br/>LangGraph + LLM]
    Planner --> Plan[Validated ChaosPlan]

    Plan --> Baseline[Baseline PUT/GET probes]
    Baseline --> Fault[Inject Toxiproxy fault]
    Fault --> During[During-fault probes<br/>and health check]
    During --> Cleanup[Remove toxic or re-enable proxy]
    Cleanup --> Recovery[Recovery PUT/GET probes]
    Recovery --> Metrics[Deterministic metrics]
    Metrics --> Score[Deterministic resilience score]
    Score --> Evidence[Metrics + observations<br/>+ health + logs]
    Evidence --> Analyzer[StackTester Analyzer Agent<br/>LLM RCA]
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
3. Generate a structured experiment plan with the Planner Agent.
4. Collect three baseline PUT/GET probe cycles for supported targets.
5. Inject the toxic, or disable the proxy for a partition.
6. Probe sequentially every two seconds while the fault is active.
7. Check application health before removing the fault.
8. Attempt fault cleanup in a `finally` block.
9. Collect three recovery probe cycles after the cleanup attempt when injection succeeded.
10. Calculate stage metrics and recovery status/time.
11. Assess resilience from the collected measurements and health data.
12. Collect recent Docker Compose logs and generate the RCA with the Analyzer Agent.

If injection fails, during-fault and recovery observations are skipped, cleanup is still attempted, and the assessment is `NOT_APPLICABLE`. Active application probes currently support only Redis and PostgreSQL; other fault targets are not actively probed.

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

Recovery scores 100 within 1 second, 80 within 5 seconds, 60 within 15 seconds, and 30 above 15 seconds. A measured non-recovery scores 0; unknown recovery or failed cleanup makes the dimension unavailable. Containment scores 100 if no unrelated dependency is impacted, 50 if one is impacted, and 0 if two or more are impacted; it is unavailable without per-dependency health data and measurable impact on the target.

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
│   ├── planner.py            # Planner Agent graph
│   ├── compose_parser.py     # Compose services and dependency graph
│   ├── models.py             # Plan, experiment, service, and fault models
│   ├── executor.py           # Fault execution, observations, orchestration
│   ├── probe.py              # Active application PUT/GET probes
│   ├── metrics.py            # Stage metrics and recovery calculations
│   ├── resilience.py         # Deterministic scoring and classification
│   ├── analyzer.py           # Analyzer Agent and RCA report generation
│   ├── client.py             # Toxiproxy REST client
│   └── scenarios.py          # Scripted fault scenarios
├── examples/                 # Example experiment plans
├── operator/                 # Inherited Kubernetes operator, CRD, Helm chart
├── tests/                    # Probe, executor, metrics, analyzer, resilience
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

### Run the Planner Agent

With `OPENAI_API_KEY` set:

```powershell
python run_planner.py
python run_planner.py path\to\docker-compose.yml
```

The default reads `docker-compose.yml`; both forms print a plan and write `chaos_plan.json` in the current directory.

### Run experiments and the Analyzer Agent

```powershell
python run_executor.py
```

The executor reads `chaos_plan.json`, runs the experiments, then invokes the Analyzer Agent for each result. There is no separate Analyzer CLI. Execution reports are written to `execution_report.json`; RCA Markdown is written under `reports/`.

### Run a custom experiment plan

```powershell
python run_executor.py examples\redis-latency-plan.json
python run_executor.py path\to\custom-plan.json
```

The executor uses the plan file's parent directory as the working directory for `docker compose logs`; keep the Compose file there when service-log collection is needed.

### Run scripted scenarios or tests

```powershell
python demo.py
pytest -q
```

`demo.py` uses the Toxiproxy client and predefined scenarios; it does not call the Planner Agent.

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
| Generated experiment plan | `chaos_plan.json` | Validated plan emitted by the Planner CLI. |
| Execution report | `execution_report.json` | Experiment status, health response, stage observations, injection/cleanup state, metrics, resilience assessment, and timings. |
| RCA report | `reports/stacktester_report_<experiment_id>.md` | Eleven-section report with measured tables and LLM narrative. |

These are local generated outputs and are excluded from Git by `.gitignore`. The RCA narrative is generated by an LLM; review its prose even though numeric tables are rendered from Python-computed values.

## 15. Testing

Run the test suite from the repository root:

```powershell
pytest -q
```

The repository currently contains **134 tests** covering probes, executor stage ordering and cleanup, metrics, analyzer evidence handling, and resilience scoring. Tests are network-free: HTTP is mocked, health/Toxiproxy dependencies are stubbed, LLM responses are faked, and executor timing is controlled. They do not validate a live Docker deployment.

## 16. Limitations

- StackTester is a local prototype and has not been validated as a production service.
- The execution report's top-level `overall_status` is derived from health checks, not per-experiment resilience assessments. Use each result's `resilience_assessment` for scored classification.
- Three baseline and recovery cycles are small samples. P95 is not used for scoring unless baseline and during-fault stages each contain at least 20 latency samples.
- Fault containment relies on one health-check snapshot; non-targeted dependency request paths are not probed.
- Active probes support only Redis and PostgreSQL. Other fault targets do not receive active application probes.
- Probe keys remain in the data stores because the demo API has no delete endpoint.
- RCA prose is LLM-generated and not independently verified. Collected Docker logs are recent lines, not filtered to the experiment time window.
- The inherited Kubernetes operator and Helm assets have not been revalidated after the probing, metrics, and scoring work. The operator does not pass `api_base_url` to the executor, so in-cluster probes would use the executor's localhost default.
- Scoring weights and thresholds are initial project rules. The default local database credentials are not production credentials.

## 17. Future Improvements

- A web dashboard for browsing experiments, metrics, scores, and RCA reports is **planned work and is not implemented**.
- Base the execution summary on resilience classifications rather than health checks.
- Collect more probe samples for stronger P95 analysis and probe non-targeted dependencies for better containment evidence.
- Make the API base URL configurable through the CLI and Kubernetes operator, then revalidate the operator workflow.

## 18. Acknowledgements and Licensing

Some components are inherited from work by Daniil Krizhanovskyi and remain covered by the original MIT license. The original copyright and license text are preserved in [`LICENSE`](LICENSE). StackTester additions include the active-probing workflow, three-stage observations, metrics and resilience engines, evidence handling in RCA generation, and their associated tests. This attribution does not claim new authorship over inherited code.
