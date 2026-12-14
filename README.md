# tp_trace

`tp_trace` is a production Python APM library built on OpenTelemetry. It provides distributed tracing and native RED (Rate, Errors, Duration) metrics instrumentation for Django, PostgreSQL, Redis, Celery, and HTTP clients, paired with a local development stack backed by [testpress/observability](https://github.com/testpress/observability) and [testpress/tp_otel_collector](https://github.com/testpress/tp_otel_collector).

---

## Repository Structure

```text
tp_trace/
├── src/tp_trace/       # Core Python SDK and framework integrations
├── dev/                # Local development stack (docker-compose.yml, observability-compose.yml, dev configs)
│   └── sample-app/     # Instrumented Django sample application and traffic generator
├── grafana/            # Canonical Grafana dashboards and datasource provisioning
├── docs/               # Core documentation
│   ├── 01-basics.md    # Observability concepts (traces, metrics, context propagation)
│   ├── 02-architecture.md # End-to-end lifecycle from tp_trace.init() to Grafana
│   └── 03-integration.md  # SDK setup and integration guide
└── tests/              # SDK test suite and e2e validation probes
```

---

## Local Setup

### Prerequisites

- Docker with Docker Compose support (v5.0.0+ for remote Git Compose includes)
- Git SSH access to `testpress/observability` and `testpress/tp_otel_collector` (or local checkouts via `OBSERVABILITY_DIR` / `COLLECTOR_DIR`)
- Python 3.8+ (for running the host SDK; Python 3.10+ required for `make lint`)

### Start the Local Observability Stack

From the repository root:

```bash
test -f .env || cp .env.example .env
make up
```

`make up` fetches the pinned upstream releases automatically over Git SSH, starts the backends (`tempo`, `prometheus`, `grafana`) and `otel-collector` (`make core-up`), and starts the sample Django app, Celery worker, and their backing services (`dev/docker-compose.yml`). On a fresh checkout, `make up` builds the image shared by the sample app and Celery worker; later runs reuse it. Run `make rebuild` to explicitly rebuild the image after changing the Dockerfile or its dependencies.

For host SDK development, run `make install`. To validate the stack configuration separately, run `make check-config` and `make check-collector-config`.

> **Note:** Root Makefile targets manage the shared observability stack (`testpress-observability` via `dev/observability-compose.yml`) and the sample-app stack (`tp-trace-dev` via `dev/docker-compose.yml`). Run `make core-up` if you only need the backends and Collector for a host-run application. The published SDK itself has no dependency on these upstream repos and only needs an OTLP endpoint (`http://localhost:4318` on the host, or `http://otel-collector:4318` on `observability-local`).

---

## How to Work With It

### Service Endpoints

Once `make rebuild` or `make up` completes, local services are accessible at:

| Service | Host URL / Port | Notes |
| --- | --- | --- |
| **Sample Django App** | <http://localhost:8002/api/> | Instrumented Django application |
| **Grafana** | <http://localhost:3001> | Anonymous admin access enabled |
| **Prometheus** | <http://localhost:9090> | TSDB metrics engine |
| **Tempo Query API** | <http://localhost:3200> | Trace store query API |
| **Tempo OTLP/gRPC** | `localhost:4327` | Traces ingress |
| **Collector OTLP** | `localhost:4318` (HTTP) / `4317` (gRPC) | Application telemetry ingress |
| **Collector Health** | <http://localhost:13133/> | Health probe endpoint |
| **SeaweedFS Filer** | <http://localhost:9003> | S3-compatible object storage & filer UI |

### Generate and Inspect Telemetry

1. **Send synthetic traffic** to the sample application:
   ```bash
   # Run standard traffic generator workload
   make traffic

   # Or run specific workload flags
   make traffic ARGS='--count 20 --redis --http'
   ```

2. **Run end-to-end smoke verification**:
   ```bash
   make smoke
   ```
   `make smoke` verifies that spans and metrics have reached Prometheus and Tempo storage.

3. **View Dashboards in Grafana**:
   - Open <http://localhost:3001>.
   - Navigate to **Dashboards > TP Trace Dashboards**.
   - Filter by Project: `otel-sample`, Cluster: `Dummy`.
   - Inspect request rates, error ratios, latency distributions, and trace waterfalls.

### Managing the Stack

```bash
# Start or stop only the shared observability stack (backends + Collector)
make core-up
make core-down

# Check container status
make ps

# View service logs
make logs SERVICE=sample-app
make logs SERVICE=otel-collector

# Restart a specific service (e.g. after updating collector config)
make restart SERVICE=otel-collector

# Stop services (preserves database and trace volumes)
make down

# Complete teardown (removes all volumes and persistent data)
make nuke
```

---

## Shared Local Observability Stack

The dev launcher (`Makefile` and `dev/observability-compose.yml`) composes two independent upstream pins under the shared `testpress-observability` Docker Compose project on the `observability-local` network:

- **Backends (`tempo`, `prometheus`, `grafana`)**: Pinned in `OBSERVABILITY_RELEASE_REF` (`adb06000ea145018acc2e6955b483a09174358cb`, `compose.local.yaml` in [testpress/observability](https://github.com/testpress/observability)).
- **OpenTelemetry Collector (`otel-collector`)**: Pinned in `COLLECTOR_RELEASE_REF` (`9dc04de5cad930e3918c38bbeb28af66c4c7be36`, `release.yaml` + `base.yaml` in [testpress/tp_otel_collector](https://github.com/testpress/tp_otel_collector)). `tp_trace` keeps no copy of the Collector YAML or image pin; `dev/observability-compose.yml` only wires local network aliases, ports, health check extension, and backend destinations (`tempo:4317` and `http://prometheus:9090/api/v1/write`).

`dev/observability-compose.yml` mounts `grafana/` dashboards and provisioning into the shared Grafana container, while `dev/docker-compose.yml` connects `sample-app` and `celery-worker` to `observability-local` (`http://otel-collector:4318`). Host applications continue to send telemetry to `http://localhost:4318` (configured in `dev/host-app.env.example`).

Port and bind overrides live in `.env` (see `.env.example`). To test upstream changes instead of the default pinned revisions:

```bash
# Override upstream Git refs
make core-up OBSERVABILITY_RELEASE_REF=<commit-or-tag> COLLECTOR_RELEASE_REF=<commit-or-tag>

# Or point at local checkouts
make core-up OBSERVABILITY_DIR=/path/to/observability COLLECTOR_DIR=/path/to/tp_otel_collector
```

To validate configuration syntax locally:

```bash
make check-config
make check-app-config
make check-collector-config
```

---

## Documentation

### Working on tp_trace

1. [Observability Basics](docs/01-basics.md) introduces the telemetry concepts
   used throughout the codebase.
2. [Architecture](docs/02-architecture.md) follows telemetry from the SDK to
   Grafana and points to the code and configuration at each stage.

### Using tp_trace in an application

1. [Integrate tp_trace into a Django app](docs/03-integration.md) to configure
   the SDK and verify that your application emits telemetry.
2. [Investigate application services in Grafana](grafana/dashboards/README.md)
   to diagnose slow requests, error spikes, and missing telemetry.

Fleet Collector deployment is managed in the `testpress` repository Ansible configuration using [testpress/tp_otel_collector](https://github.com/testpress/tp_otel_collector).
Central and shared local observability server infrastructure (Tempo, Prometheus, Loki, Grafana) is managed in [testpress/observability](https://github.com/testpress/observability).
