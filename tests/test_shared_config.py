"""Ensure local development consumes the shared observability and Collector stacks."""

from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parents[1]
OBSERVABILITY_REF = "adb06000ea145018acc2e6955b483a09174358cb"
COLLECTOR_REF = "9dc04de5cad930e3918c38bbeb28af66c4c7be36"


def _yaml(name):
    return yaml.safe_load((ROOT / name).read_text())


def test_app_compose_connects_to_shared_observability_network():
    compose = _yaml("dev/docker-compose.yml")
    services = compose["services"]
    for removed in ("tempo", "prometheus", "grafana", "otel-collector"):
        assert removed not in services
    assert compose["networks"]["observability-local"] == {
        "external": True,
        "name": "observability-local",
    }
    for app_service in ("sample-app", "celery-worker"):
        assert "observability-local" in services[app_service]["networks"]
        assert "otel-collector" not in services[app_service].get("depends_on", {})
        assert services[app_service]["environment"]["TP_TRACE_ENDPOINT"] == (
            "${TP_TRACE_ENDPOINT:-http://otel-collector:4318}"
        )


def test_observability_compose_pins_shared_stack_and_mounts_tp_trace_dashboards():
    obs = _yaml("dev/observability-compose.yml")
    assert obs["include"] == [
        {
            "path": (
                "${OBSERVABILITY_COMPOSE_FILE:-"
                f"git@github.com:testpress/observability.git#{OBSERVABILITY_REF}:compose.local.yaml"
                "}"
            )
        },
        {
            "path": (
                "${COLLECTOR_COMPOSE_FILE:-"
                f"git@github.com:testpress/tp_otel_collector.git#{COLLECTOR_REF}:release.yaml"
                "}"
            )
        },
    ]

    collector = obs["services"]["otel-collector"]
    assert "image" not in collector
    assert "command" not in collector
    assert "volumes" not in collector
    assert collector["environment"]["OTEL_COLLECTOR_TEMPO_ENDPOINT"] == "tempo:4317"
    assert (
        collector["environment"]["OTEL_COLLECTOR_PROMETHEUS_REMOTE_WRITE_ENDPOINT"]
        == "http://prometheus:9090/api/v1/write"
    )
    assert "otel-collector" in collector["networks"]["observability-local"]["aliases"]
    assert "${LOCAL_BIND_ADDRESS:-127.0.0.1}:${OTLP_HTTP_PORT:-4318}:4318" in collector["ports"]
    assert "${LOCAL_BIND_ADDRESS:-127.0.0.1}:${OTLP_GRPC_PORT:-4317}:4317" in collector["ports"]

    grafana_volumes = obs["services"]["grafana"]["volumes"]
    assert "../grafana/provisioning/dashboards/dashboards.yaml:/etc/grafana/provisioning/dashboards/tp-trace-dashboards.yaml:ro" in grafana_volumes
    assert "../grafana/dashboards:/etc/grafana/dashboards:ro" in grafana_volumes


def test_duplicate_backend_configs_and_sync_targets_are_removed():
    for path in (
        "dev/otel-collector.yaml",
        "dev/otel-collector",
        "dev/tempo",
        "dev/prometheus",
        "dev/.observability-infra",
    ):
        assert not (ROOT / path).exists(), path
    makefile = (ROOT / "Makefile").read_text()
    assert "OBSERVABILITY_REPO ?= git@github.com:testpress/observability.git" in makefile
    assert f"OBSERVABILITY_RELEASE_REF ?= {OBSERVABILITY_REF}" in makefile
    assert "OBSERVABILITY_DIR ?=" in makefile
    assert "COLLECTOR_REPO ?= git@github.com:testpress/tp_otel_collector.git" in makefile
    assert f"COLLECTOR_RELEASE_REF ?= {COLLECTOR_REF}" in makefile
    assert "COLLECTOR_DIR ?=" in makefile
    assert "OBSERVABILITY_PROJECT ?= testpress-observability" in makefile
    assert "validate --config=/etc/otel-collector/base.yaml" in makefile
    assert "sync-observability" not in makefile
    assert re.search(r"^core-up:.*", makefile, re.MULTILINE)
