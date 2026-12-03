"""Ensure local entry points consume the canonical configs."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _yaml(name):
    return yaml.safe_load((ROOT / name).read_text())


def test_local_services_mount_config_files():
    local = _yaml("dev/docker-compose.yml")["services"]
    for service, target, source in (
        (local["tempo"], "/etc/tempo/tempo.yaml", "./.observability-infra/config/tempo.yaml"),
        (local["prometheus"], "/etc/prometheus/prometheus.yaml", "./.observability-infra/config/prometheus-local.yaml"),
        (local["otel-collector"], "/etc/otelcol-contrib/config.yaml", "../config/otel-collector.yaml"),
    ):
        assert source + ":" + target + ":ro" in service["volumes"]


def test_local_collector_only_overrides_expected_environment():
    env = _yaml("dev/docker-compose.yml")["services"]["otel-collector"]["environment"]
    allowed = {"GOMEMLIMIT", "GOGC", "OTEL_COLLECTOR_INSTANCE", "OTEL_COLLECTOR_ALIAS", "OTEL_COLLECTOR_EXTENSIONS"}
    assert all(key in allowed or key.endswith(("_BIND", "_ENDPOINT")) for key in env)
    assert not (ROOT / "dev/otel-collector").exists()
    assert not (ROOT / "dev/tempo").exists()
    assert not (ROOT / "dev/prometheus").exists()


def test_health_listener_is_disabled_by_default_and_enabled_locally():
    config = _yaml("config/otel-collector.yaml")
    assert config["service"]["extensions"] == "${env:OTEL_COLLECTOR_EXTENSIONS:-[]}"
    local = _yaml("dev/docker-compose.yml")["services"]["otel-collector"]["environment"]
    assert yaml.safe_load(local["OTEL_COLLECTOR_EXTENSIONS"]) == ["health_check"]


def test_local_tempo_publishes_grpc_port_for_vm_collectors():
    local = _yaml("dev/docker-compose.yml")["services"]["tempo"]
    assert "${DEV_BIND_ADDRESS:-0.0.0.0}:4327:4317" in local["ports"]
