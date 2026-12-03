# The Chaos Monkey Agent

![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![License MIT](https://img.shields.io/badge/license-MIT-green)
![Helm v2](https://img.shields.io/badge/helm-v2%20chart-blueviolet)

**AI-driven chaos engineering** for microservice ensembles. Uses LangGraph agents to automatically plan, execute, and analyze fault-injection experiments via toxiproxy sidecars — locally with Docker Compose or at scale as a Kubernetes Operator.

## Features

- **PlannerAgent** — LLM parses your docker-compose.yml, builds a dependency graph, and generates a prioritized experiment plan
- **ExecutorAgent** — runs experiments sequentially: inject fault → wait → healthcheck → cleanup
- **AnalyzerAgent** — collects service logs, generates LLM-powered Root Cause Analysis reports (in Russian)
- **Circuit Breakers** — target API includes per-upstream circuit breakers with configurable thresholds
- **K8s Operator** — kopf-based operator reconciles `ChaosExperiment` Custom Resources
- **Helm Chart** — production-ready chart with RBAC, ServiceMonitor, configurable resources
- **Prometheus Metrics** — experiment counters, duration histograms, phase gauges

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                        Chaos Agent                              │
│                                                                 │
│  ┌────────────┐    ┌────────────────┐    ┌──────────────────┐   │
│  │  Planner   │───▶│    Executor    │───▶│    Analyzer      │   │
│  │  (LLM)     │    │ (toxiproxy API)│    │ (LLM RCA)        │   │
│  └────────────┘    └───────┬────────┘    └──────────────────┘   │
│                            │                                     │
└────────────────────────────┼─────────────────────────────────────┘
                             │
              ┌──────────────┼──────────────┐
              ▼              ▼              ▼
     ┌────────────┐  ┌────────────┐  ┌──────────┐
     │ toxiproxy  │  │ toxiproxy  │  │   API    │
     │   redis    │  │    db      │  │ (FastAPI)│
     │ :8474 API  │  │ :8475 API  │  │  :8080   │
     └─────┬──────┘  └─────┬──────┘  └──────────┘
           ▼               ▼
     ┌─────────┐     ┌──────────┐
     │  Redis  │     │ Postgres │
     └─────────┘     └──────────┘
```

## Quick Start: Docker Compose (Local)

```bash
# 1. Start the ensemble
docker compose up -d --build

# 2. Verify health
curl http://localhost:8080/health

# 3. Run the LangGraph planner (generates chaos_plan.json)
export OPENAI_API_KEY="sk-..."
pip install -e .
python run_planner.py

# 4. Execute the plan against live services
python run_executor.py

# 5. Or run the classic demo scenarios
python demo.py
```

## Quick Start: Kubernetes Operator

```bash
# 1. Build the operator image
docker build -t chaos-operator:latest -f operator/Dockerfile .

# 2. Install via Helm
helm install chaos-op operator/chart/chaos-operator \
  --namespace chaos-system --create-namespace \
  --set openaiApiKey=$OPENAI_API_KEY

# 3. Apply a ChaosExperiment CR
kubectl apply -f operator/manifests/example-cr.yaml

# 4. Watch progress
kubectl get chex -w
```

### Example CR (inline experiments)

```yaml
apiVersion: chaos.agent.io/v1alpha1
kind: ChaosExperiment
metadata:
  name: redis-latency-test
spec:
  experiments:
    - experimentId: exp-redis-latency-01
      targetService: redis
      faultType: latency
      durationSeconds: 30
      rationale: "Test API resilience under Redis latency"
      expectedImpact: "Increased response times"
      riskLevel: medium
      rollback: "Remove latency toxic"
      latencyMs: 500
      jitterMs: 100
  proxyApiMap:
    redis: "http://toxiproxy-redis:8474"
    postgres: "http://toxiproxy-db:8474"
  healthcheckUrl: "http://api:8000/health"
```

## API Endpoints (Target Service)

| Method | Path                | Description              |
|--------|---------------------|--------------------------|
| GET    | `/health`           | Health check (redis + pg)|
| PUT    | `/kv/{key}?value=v` | Write to Redis           |
| GET    | `/kv/{key}`         | Read from Redis          |
| PUT    | `/db/{key}?value=v` | Write to PostgreSQL      |
| GET    | `/db/{key}`         | Read from PostgreSQL     |

## Supported Fault Types

| Fault       | Effect                                      |
|-------------|---------------------------------------------|
| `latency`   | Add delay (ms) + jitter to data             |
| `bandwidth` | Limit throughput (KB/s)                     |
| `timeout`   | Stop forwarding, close after timeout        |
| `slicer`    | Slice data into small chunks with delay     |
| `partition` | Full disable of the proxy (network cut)     |

## CRD Reference (`ChaosExperiment`)

| Spec Field            | Type     | Description                                         |
|-----------------------|----------|-----------------------------------------------------|
| `composeConfigMapRef` | string   | ConfigMap name with `docker-compose.yml` (mode 1)   |
| `experiments`         | array    | Inline experiments list (mode 2, skips Planner)     |
| `proxyApiMap`         | object   | `{proxy_name: toxiproxy_api_url}`                   |
| `healthcheckUrl`      | string   | URL for post-fault health assessment                |
| `modelName`           | string   | LLM model (default: `gpt-4o-mini`)                 |
| `dryRun`              | boolean  | Plan only, don't execute (default: `false`)         |
| `targetNamespace`     | string   | Namespace for pod log collection                    |
| `targetPodSelector`   | object   | Label selector for log collection pods              |

**Status fields:** `phase`, `plan`, `results`, `overallStatus`, `totalExperiments`, `startedAt`, `completedAt`, `conditions`

## Prometheus Metrics

| Metric                                | Type      | Labels                                  |
|---------------------------------------|-----------|-----------------------------------------|
| `chaos_experiments_total`             | Counter   | `name`, `fault_type`, `target_service`, `result` |
| `chaos_experiment_duration_seconds`   | Histogram | `name`, `fault_type`, `target_service`  |
| `chaos_experiment_phase`              | Gauge     | `name`, `namespace`                     |
| `chaos_planner_errors_total`          | Counter   | `name`                                  |
| `chaos_executor_errors_total`         | Counter   | `name`, `experiment_id`                 |

## Project Structure

```
.
├── api/                        # Target FastAPI service (with circuit breakers)
│   ├── app/main.py
│   ├── app/circuitbreaker.py
│   ├── app/config.py
│   └── Dockerfile
├── chaos_agent/                # Core agent modules (reused by operator)
│   ├── models.py               # Pydantic models (ChaosExperiment, ChaosPlan, etc.)
│   ├── planner.py              # LangGraph PlannerAgent
│   ├── executor.py             # LangGraph ExecutorAgent
│   ├── analyzer.py             # LLM-powered RCA generation
│   ├── compose_parser.py       # docker-compose.yml parser
│   ├── client.py               # ToxiproxyClient (httpx)
│   └── scenarios.py            # Programmatic chaos scenarios
├── operator/                   # Kubernetes Operator
│   ├── operator.py             # kopf handlers (reconcile loop)
│   ├── metrics.py              # Prometheus metrics
│   ├── k8s_logs.py             # In-cluster pod log collector
│   ├── Dockerfile
│   ├── crd/                    # ChaosExperiment CRD
│   ├── manifests/              # Raw K8s manifests (RBAC, Deployment, example CR)
│   └── chart/chaos-operator/   # Helm chart
│       ├── Chart.yaml
│       ├── values.yaml
│       └── templates/
├── toxiproxy/                  # Toxiproxy sidecar configs
├── docker-compose.yml          # Local dev ensemble
├── run_planner.py              # CLI: generate chaos plan
├── run_executor.py             # CLI: execute chaos plan
├── demo.py                     # Classic demo scenarios
├── pyproject.toml
└── LICENSE
```

## Configuration

### Environment Variables

| Variable         | Required | Description                    |
|------------------|----------|--------------------------------|
| `OPENAI_API_KEY` | Yes      | OpenAI API key for LLM agents |

### Helm `values.yaml` Highlights

| Key                        | Default            | Description                          |
|----------------------------|--------------------|--------------------------------------|
| `replicaCount`             | `1`                | Operator replicas                    |
| `image.repository`         | `chaos-operator`   | Operator image                       |
| `image.tag`                | `latest`           | Image tag                            |
| `resources.requests.cpu`   | `100m`             | CPU request                          |
| `resources.limits.memory`  | `512Mi`            | Memory limit                         |
| `serviceMonitor.enabled`   | `true`             | Create Prometheus ServiceMonitor     |
| `openaiApiKey`             | `""`               | API key (or use `existingSecret`)    |
| `crd.install`              | `true`             | Manage CRD lifecycle via Helm        |

## Rollback

```bash
# Reset all toxiproxy state (local dev)
python -c "
from chaos_agent import ToxiproxyClient
ToxiproxyClient('http://localhost:8474').reset()
ToxiproxyClient('http://localhost:8475').reset()
"

# Tear down Docker Compose
docker compose down -v

# Uninstall K8s operator
helm uninstall chaos-op -n chaos-system
```

## License

[MIT](LICENSE)
