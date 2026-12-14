# Local Development Stack

Follow the root [local setup guide](../README.md#local-setup) for prerequisites,
startup, traffic generation, telemetry checks, and shutdown.

| Path | Purpose |
|---|---|
| `docker-compose.yml` | Local `sample-app`, `celery-worker`, and app dependencies (`postgres`, `redis`, `rabbitmq`, `seaweedfs`, `external-api`) connected to `observability-local` |
| `observability-compose.yml` | Pinned `testpress/observability` (`compose.local.yaml`) and `testpress/tp_otel_collector` (`release.yaml`) includes, Collector local wiring, and `tp_trace` Grafana dashboard mounts |
| `sample-app/` | Django application, Celery worker, Dockerfile, and traffic generator |
| `host-app.env.example` | SDK environment example for a host-run application |

This directory contains local development infrastructure. Fleet Collector deployment
is managed in the `testpress` repository Ansible configuration using
`testpress/tp_otel_collector`, and shared local/central backend infrastructure (Tempo,
Prometheus, Loki, Grafana) is managed in `testpress/observability`.

## Stack configuration

The local backend stack (`tempo`, `prometheus`, `grafana`) comes from
`testpress/observability` (`OBSERVABILITY_RELEASE_REF=adb06000ea145018acc2e6955b483a09174358cb`,
`compose.local.yaml`), and the OpenTelemetry Collector image and `base.yaml` bundle come
from `testpress/tp_otel_collector` (`COLLECTOR_RELEASE_REF=9dc04de5cad930e3918c38bbeb28af66c4c7be36`,
`release.yaml`). Both are fetched automatically via [`observability-compose.yml`](observability-compose.yml)
and the root `Makefile` using your Git SSH credentials. `tp_trace` keeps no copy of the
Collector YAML or image pin, and the published SDK only needs an OTLP endpoint.

To test against upstream Git refs or local checkouts:

```bash
# Override upstream Git refs
make core-up OBSERVABILITY_RELEASE_REF=<commit-or-tag> COLLECTOR_RELEASE_REF=<commit-or-tag>

# Or point at local checkouts
make core-up OBSERVABILITY_DIR=/path/to/observability COLLECTOR_DIR=/path/to/tp_otel_collector
```

(`OBSERVABILITY_INFRA_DIR` is still accepted as an alias for `OBSERVABILITY_DIR`.)

Local overrides belong in the root `.env`. Run `make up` (or `make core-up`) after changing
container environment values; use `make restart SERVICE=otel-collector` to reload edits when
testing with a local `COLLECTOR_DIR` checkout.

### VM Collector connectivity

For application -> VM Collector -> local storage, point `TP_TRACE_ENDPOINT` at `http://<vm-host>:4318`.
The VM Collector sends traces to `<development-host>:4327` and metrics to
`http://<development-host>:9090/api/v1/write`. Because `testpress/observability` binds ports to
`127.0.0.1` by default, set `LOCAL_BIND_ADDRESS=0.0.0.0` in `.env` when a VM must reach the
development host.
