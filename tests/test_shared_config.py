"""Ensure local development consumes the shared observability-infra stack."""

from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parents[1]
PINNED_REF = "340595762163418dc8d6bf94a60c4106b0d68487"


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
                f"git@github.com:testpress/observability-infra.git#{PINNED_REF}:compose.local.yaml"
                "}"
            )
        }
    ]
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
    assert f"OBSERVABILITY_INFRA_REF ?= {PINNED_REF}" in makefile
    assert "OBSERVABILITY_PROJECT ?= testpress-observability" in makefile
    assert "OBSERVABILITY_INFRA_DIR ?=" in makefile
    assert "validate --config=/etc/otel-collector/base.yaml" in makefile
    assert "sync-observability" not in makefile
    assert re.search(r"^core-up:.*", makefile, re.MULTILINE)
