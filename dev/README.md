# Local Development Stack

Follow the root [local setup guide](../README.md#local-setup) for prerequisites,
startup, traffic generation, telemetry checks, and shutdown.

| Path | Purpose |
|---|---|
| `docker-compose.yml` | Local `sample-app`, `celery-worker`, and app dependencies (`postgres`, `redis`, `rabbitmq`, `seaweedfs`, `external-api`) connected to `observability-local` |
| `observability-compose.yml` | Pinned `testpress/observability-infra` `compose.local.yaml` include and `tp_trace` Grafana dashboard mounts |
| `sample-app/` | Django application, Celery worker, Dockerfile, and traffic generator |
| `host-app.env.example` | SDK environment example for a host-run application |

This directory contains local development infrastructure. Collector deployment is
managed in the `testpress` repository Ansible configuration, and shared local/central
observability server infrastructure is managed in `observability-infra`.

## Stack configuration

Shared local Collector, Tempo, Prometheus, and Grafana configuration lives in
`testpress/observability-infra` and is fetched automatically from the pinned revision via
[`observability-compose.yml`](observability-compose.yml) and the root `Makefile` using your
Git SSH credentials.

To test against local changes in an `observability-infra` checkout:

```bash
make core-up OBSERVABILITY_INFRA_DIR=/path/to/observability-infra
```

Local overrides belong in the root `.env`. Run `make up` (or `make core-up`) after changing
container environment values; use `make restart SERVICE=otel-collector` to reload edits when
testing with a local `OBSERVABILITY_INFRA_DIR` checkout.

### VM Collector connectivity

For application → VM Collector → local storage, point `TP_TRACE_ENDPOINT` at `http://<vm-host>:4318`.
The VM Collector sends traces to `<development-host>:4327` and metrics to
`http://<development-host>:9090/api/v1/write`. Because `observability-infra` binds ports to
`127.0.0.1` by default, set `LOCAL_BIND_ADDRESS=0.0.0.0` in `.env` when a VM must reach the
development host.
