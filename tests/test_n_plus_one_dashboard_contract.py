"""Dashboard contracts for the repeated-query signal."""

import json
import os
from pathlib import Path
import re
from typing import Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASHBOARDS = ROOT / "grafana/dashboards"


def _load(relative):
    return json.loads((DASHBOARDS / relative).read_text())


def _all_targets(dashboard):
    for panel in dashboard.get("panels", []):
        for target in panel.get("targets", []):
            yield panel, target


def _collector_config_path() -> Optional[Path]:
    for env_var in ("COLLECTOR_DIR", "TP_OTEL_COLLECTOR_DIR"):
        override = os.getenv(env_var)
        if override:
            candidate = Path(override).expanduser() / "base.yaml"
            if candidate.exists():
                return candidate
    compose_text = (ROOT / "dev/observability-compose.yml").read_text()
    match = re.search(r"#([0-9a-f]{40}):release\.yaml", compose_text)
    if match:
        cached = Path.home() / ".cache/docker-compose" / match.group(1) / "base.yaml"
        if cached.exists():
            return cached
    return None


def _load_collector_config_text() -> str:
    path = _collector_config_path()
    if path is None:
        pytest.skip("tp_otel_collector config not cached locally; run make check-config or set COLLECTOR_DIR")
    return path.read_text()


def test_n_plus_one_detail_has_live_metric_and_tempo_evidence():
    dashboard = _load("Supporting Dashboards/n_plus_one_detail.json")
    panels = {p.get("id"): p for p in dashboard["panels"]}

    total_panel = panels[10]
    assert total_panel["title"] == "Total Requests"
    assert total_panel["datasource"]["type"] == "prometheus"
    assert "apm_calls_total" in total_panel["targets"][0]["expr"]

    matched_panel = panels[11]
    assert matched_panel["title"] == "Sampled Traces Matched"
    assert matched_panel["datasource"]["type"] == "tempo"
    assert matched_panel["targets"][0]["tableType"] == "traces"
    assert "by(span.db.query.text)" in matched_panel["targets"][0]["query"]
    assert "count() >= 15" in matched_panel["targets"][0]["query"]

    for pid in (12, 20):
        panel = panels[pid]
        assert panel["datasource"] == {"type": "datasource", "uid": "-- Dashboard --"}
        assert panel["targets"][0]["panelId"] == 30
        assert panel["targets"][0]["withTransforms"] is False

    traces_panel = panels[30]
    assert traces_panel["datasource"]["type"] == "tempo"
    trace_query = traces_panel["targets"][0]["query"]
    for predicate in (
        'resource.project_name =~ "${project:regex}"',
        'resource.cluster_name =~ "${cluster:regex}"',
        'span.db.system = "postgresql"',
        'span.db.operation != "SET"',
        'span.db.query.text != ""',
        'span.django.route =~ "${route}"',
        "by(span.db.query.text)",
        "count() >= 15",
        "select(span.db.query.text, span.django.route, span.institute, span.db.operation)",
    ):
        assert predicate in trace_query
    assert "${route:regex}" not in trace_query


def test_operational_issue_link_passes_method_and_route_separately():
    dashboard = _load("Supporting Dashboards/operational_issues.json")
    for panel in dashboard.get("panels", []):
        if panel.get("title") != "All Detected Operational Issues":
            continue
        for override in panel.get("fieldConfig", {}).get("overrides", []):
            for prop in override.get("properties", []):
                if prop.get("id") == "links":
                    url = prop["value"][0]["url"]
                    assert "var-method=${__data.fields.http_method:percentencode}" in url
                    assert "var-route=${__data.fields.http_route:percentencode}" in url
                    return
    raise AssertionError("operational issue panel link override not found")


def test_dynamic_issue_cards_pass_route_and_method_independently():
    for relative in ("Supporting Dashboards/operational_issues.json", "service_catalog.json"):
        dashboard = _load(relative)
        panels = [p for p in dashboard["panels"] if p.get("options", {}).get("content")]
        assert panels
        content = "\n".join(p["options"]["content"] for p in panels)
        assert "{{issueUrl this}}" in content
        assert "var-operation={{http_method}}%20{{http_route}}" not in content


def test_repeated_query_dashboards_use_mixed_tempo_and_drop_removed_metrics():
    dashboards = {
        "operational": _load("Supporting Dashboards/operational_issues.json"),
        "catalog": _load("service_catalog.json"),
        "detail": _load("Supporting Dashboards/n_plus_one_detail.json"),
    }
    for d in dashboards.values():
        for _, t in _all_targets(d):
            expr = t.get("expr", "")
            assert "apm_repeated_query_affected_requests_total" not in expr
            assert "apm_n_plus_one_total" not in expr
        for var in d.get("templating", {}).get("list", []):
            assert "apm_repeated_query_affected_requests_total" not in str(var.get("query", ""))
            assert "apm_repeated_query_affected_requests_total" not in str(var.get("definition", ""))

    for name, pid in (("catalog", 160), ("operational", 20)):
        panel = next(p for p in dashboards[name]["panels"] if p.get("id") == pid)
        assert panel["datasource"] == {"type": "datasource", "uid": "-- Mixed --"}
        assert panel["transformations"] == [{"id": "concatenate", "options": {"frameNameMode": "drop"}}]
        h_target = next(t for t in panel["targets"] if t.get("refId") == "H")
        assert h_target["datasource"]["type"] == "tempo"
        assert h_target["queryType"] == "traceql"
        assert "by(span.db.query.text)" in h_target["query"]
        assert "count() >= 15" in h_target["query"]
        helpers = panel["options"]["helpers"]
        assert "dedupeIssues" in helpers
        assert "normalizeRowKeys" in helpers
        assert "row.http_method || '$__all'" in helpers

    warning_panel = next(p for p in dashboards["operational"]["panels"] if p.get("id") == 12)
    assert warning_panel["datasource"] == {"type": "datasource", "uid": "-- Dashboard --"}
    assert warning_panel["targets"][0]["panelId"] == 20
    assert warning_panel["targets"][0]["withTransforms"] is True
    assert "countWarnings" in warning_panel["options"]["helpers"]


def test_service_catalog_django_queries_use_server_span_kind():
    """Ensure Django targets in service_catalog.json do not match internal spans."""
    dashboard = _load("service_catalog.json")
    for panel, target in _all_targets(dashboard):
        expr = target.get("expr", "")
        if 'normalized_service="django"' in expr:
            assert 'span_kind!="SPAN_KIND_INTERNAL"' not in expr, (
                f"Panel '{panel.get('title')}' target '{target.get('refId')}' uses "
                "span_kind!='SPAN_KIND_INTERNAL' which aggregates internal spans."
            )


def test_service_overview_counts_collector_server_spans():
    """Collector totals include server spans and exclude internal spans."""
    dashboard = _load("Supporting Dashboards/service_overview.json")
    panel = next(p for p in dashboard["panels"] if p.get("title") == "Requests and Errors")
    targets = {target["refId"]: target["expr"] for target in panel["targets"]}

    assert 'error="true"' in targets["B"]
    for expr in targets.values():
        assert 'span_kind!~"SPAN_KIND_INTERNAL"' in expr


def test_service_overview_error_rate_selects_whole_metric_source():
    """Error numerator and denominator must use the same metric source."""
    dashboard = _load("Supporting Dashboards/service_overview.json")
    panel = next(p for p in dashboard["panels"] if p.get("title") == "Error Rate Over Time")
    expr = panel["targets"][0]["expr"]

    assert "rate(calls_total{" not in expr
    assert "apm:calls:increase1m{" in expr
    assert 'span_kind!="SPAN_KIND_INTERNAL"' in expr
    assert expr.count('error="true"') == 2


def test_service_overview_graphs_use_export_aware_windows_for_sparse_counters():
    """Short refresh intervals must not hide counters exported less frequently."""
    dashboard = _load("Supporting Dashboards/service_overview.json")
    panels = {panel["title"]: panel for panel in dashboard["panels"]}
    for title in (
        "Requests and Errors",
        "Error Rate Over Time",
        "Latency Percentiles (P50 / P95 / P99)",
        "Request time breakdown",
    ):
        expressions = [target.get("expr", "") for target in panels[title]["targets"] if target.get("expr")]
        live_expressions = [
            target.get("expr", "")
            for target in panels[title]["targets"]
            if target.get("expr") and not (target.get("legendFormat") or "").endswith("Baseline")
        ]
        assert expressions
        assert live_expressions
        assert all(("$__rate_interval" in expr) or ("[5m]" in expr) for expr in live_expressions)
        if title == "Request time breakdown":
            # Range-wide activity gates hide empty dependencies without removing
            # their zero intervals elsewhere in the displayed time range.
            assert all("[$__range] @ end()" in expr for expr in expressions[1:])
        else:
            assert all("$__range" not in expr for expr in expressions)
        # Dynamic scaling: targets delegate interval to the datasource (timeInterval: 1m)
        # and maxDataPoints so multi-day windows scale step resolution.
        assert all(not target.get("interval") for target in panels[title]["targets"])


def test_collector_spanmetrics_pipeline_and_filters():
    """All recording spans reach RED aggregation before independent storage filtering."""
    import yaml

    details = _load("Supporting Dashboards/operation_details.json")
    panel_301 = next(p for p in details["panels"] if p["id"] == 301)
    assert "select(span.http.status_code, span.url.full, span.url.query, span.db.query.text)" in panel_301["targets"][0]["query"]

    cfg = yaml.safe_load(_load_collector_config_text())
    pipelines = cfg["service"]["pipelines"]
    metrics = pipelines["traces/spanmetrics"]
    assert metrics["receivers"] == ["otlp"]
    assert metrics["exporters"] == ["routing/spanmetrics"]
    assert metrics["processors"] == [
        "memory_limiter", "resource/drop_metric_institute", "filter/spanmetrics_drop_internal",
    ]
    assert pipelines["traces/spanmetrics_sql"]["receivers"] == ["routing/spanmetrics"]
    assert pipelines["traces/spanmetrics_sql"]["exporters"] == ["spanmetrics"]
    assert pipelines["traces/spanmetrics_sql"]["processors"] == [
        "transform/sql_add_probe", "redaction/sql", "transform/sql_check_probe",
        "resource/drop_ephemeral", "transform/spanmetrics_route", "transform/spanmetrics_sanitize", "batch",
    ]
    assert pipelines["traces/spanmetrics_non_sql"]["receivers"] == ["routing/spanmetrics"]
    assert pipelines["traces/spanmetrics_non_sql"]["exporters"] == ["spanmetrics"]
    assert pipelines["traces/spanmetrics_non_sql"]["processors"] == [
        "resource/drop_ephemeral", "transform/spanmetrics_route", "transform/spanmetrics_sanitize", "batch",
    ]
    routing = cfg["connectors"]["routing/spanmetrics"]
    assert routing["default_pipelines"] == ["traces/spanmetrics_non_sql"]
    assert routing["table"][0]["pipelines"] == ["traces/spanmetrics_sql"]
    route_condition = routing["table"][0]["condition"]
    for key in ("db.query.text", "db.query", "db.statement", "db.statement.full", "db.statement.fingerprint"):
        assert f'span.attributes["{key}"] != nil' in route_condition
    assert '(scope.name == "tp_trace.postgres" and span.name == "db.query")' in route_condition
    assert pipelines["traces"]["processors"] == [
        "memory_limiter", "filter/drop_unsampled",
        "transform/sql_add_probe", "redaction/sql", "transform/sql_check_probe",
        "resource/drop_ephemeral", "batch",
    ]
    assert cfg["processors"]["transform/sql_add_probe"]["error_mode"] == "propagate"
    assert cfg["processors"]["transform/sql_check_probe"]["error_mode"] == "propagate"
    assert cfg["processors"]["redaction/sql"]["db_sanitizer"]["sql"]["enabled"] is True
    assert "db.query.text" in cfg["processors"]["redaction/sql"]["db_sanitizer"]["sql"]["attributes"]
    assert "tail_sampling" not in cfg["processors"]
    assert "filter/drop_unsampled" not in metrics["processors"]
    assert "filter/drop_unsampled" in pipelines["traces"]["processors"]
    assert cfg["processors"]["filter/drop_unsampled"]["trace_conditions"] == [
        'span.attributes["tp_trace.sampled"] == nil or not IsBool(span.attributes["tp_trace.sampled"]) or span.attributes["tp_trace.sampled"] != true',
    ]
    assert pipelines["traces"]["exporters"] == ["otlp/tempo"]
    assert "spanmetrics" in pipelines["metrics"]["receivers"]
    connector = cfg["connectors"]["spanmetrics"]
    assert connector["aggregation_temporality"] == "AGGREGATION_TEMPORALITY_CUMULATIVE"
    assert connector["histogram"]["unit"] == "ms"
    assert connector["metrics_expiration"] == connector["series_expiration"] == "5m"
    assert connector["aggregation_cardinality_limit"] == 5000
    assert "span.name" in connector["exclude_dimensions"]
    assert "institute" not in [dimension["name"] for dimension in connector["dimensions"]]
    assert cfg["processors"]["filter/spanmetrics_drop_internal"]["trace_conditions"] == [
        "span.kind == SPAN_KIND_INTERNAL",
    ]


def test_dashboard_links_use_queryparam_not_raw_for_project():
    """Ensure dashboard links pass ${project:queryparam} instead of ${project:raw}."""
    for p in DASHBOARDS.rglob("*.json"):
        content = p.read_text()
        assert "var-project=${project:raw}" not in content, (
            f"{p.name} contains 'var-project=${{project:raw}}' which breaks 'All' selection."
        )


def test_shared_delta_pipeline_preserves_worker_streams():
    import yaml

    # Read native Collector environment fallbacks; validate actual expansion with
    # the pinned Collector binary in the explicit configuration check.
    text = _load_collector_config_text()
    text = re.sub(r"\$\{env:[A-Z0-9_]+(?::-([^}]*))?\}", lambda match: match.group(1) or "test", text)
    cfg = yaml.safe_load(text)
    processors = cfg["service"]["pipelines"]["metrics"]["processors"]
    assert processors.index("memory_limiter") < processors.index("deltatocumulative") < processors.index("batch")
    assert cfg["processors"]["deltatocumulative"] == {"max_stale": "5m", "max_streams": 50000}
    # Only resource attributes may be stripped; worker_id on datapoints isolates writers.
    assert not any(name.startswith("transform/") for name in processors)
    # Verify SDK version/language/name attributes are stripped from metric resources
    dropped_keys = [attr["key"] for attr in cfg["processors"]["resource/drop_ephemeral"]["attributes"]]
    for sdk_key in ("telemetry.sdk.version", "telemetry.sdk.language", "telemetry.sdk.name"):
        assert sdk_key in dropped_keys
    for name in ("prometheusremotewrite", "prometheusremotewrite/internal"):
        assert cfg["exporters"][name]["remote_write_queue"] == {
            "enabled": True, "queue_size": 1000, "num_consumers": 1,
        }


def test_n_plus_one_detail_handles_flat_new_series_for_apm_calls(tmp_path):
    """Verify that N+1 Detail Panels 10 and 12 handle flat new route counters on apm_calls_total."""
    from tests.test_red_dashboard_contract import evaluate

    dashboard = _load("Supporting Dashboards/n_plus_one_detail.json")
    p10 = next(p for p in dashboard["panels"] if p["id"] == 10)
    expr_p10 = re.sub(r"\$\{[^}]+\}", ".*", p10["targets"][0]["expr"]).replace("$__range", "1h")
    expr_p10 = expr_p10.replace('http_route=".*"', 'http_route="/new-route/"')

    series = [
        {
            "series": (
                'apm_calls_total{instance="i1",institute="demo",project_name="test",'
                'cluster_name="dev",normalized_service="django",http_method="GET",'
                'http_route="/new-route/",span_kind="SPAN_KIND_SERVER"}'
            ),
            "values": "10x30",
        },
    ]

    evaluate(tmp_path, expr_p10, series, [{"labels": "{}", "value": 10}])


def test_collector_red_queries_do_not_require_removed_sdk_labels_or_scopes():
    """Collector RED remains queryable without legacy SDK RED datapoints."""
    for path in DASHBOARDS.rglob("*.json"):
        dashboard = json.loads(path.read_text())
        for _, target in _all_targets(dashboard):
            expr = target.get("expr", "")
            for labels in re.findall(r'apm_(?:calls_total|duration_milliseconds\w*)\{([^}]+)\}', expr):
                assert "worker_id" not in labels, path
                assert "metric_source" not in labels, path
            assert not re.search(
                r'apm_cardinality_(?:limit|tracked)\{[^}]*scope\s*(?:=|=~)\s*"(?:route|service|operation)',
                expr,
            ), path


def test_dashboards_only_query_collector_red_metrics():
    for path in DASHBOARDS.rglob("*.json"):
        text = path.read_text()
        assert not re.search(r"(?<!apm_)(?<!apm:)\bcalls_total\b|(?<!apm_)(?<!apm:)\bduration_milliseconds", text), path
        for _, target in _all_targets(json.loads(text)):
            if "apm_calls_total" in target.get("expr", ""):
                assert "span_name" not in target["expr"], path


def test_institute_is_trace_only_and_does_not_filter_metric_queries():
    for path in DASHBOARDS.rglob("*.json"):
        text = path.read_text()
        dashboard = json.loads(text)
        for _, target in _all_targets(dashboard):
            expr = target.get("expr", "")
            assert "institute" not in expr, path
        assert "${institute" not in text, path
        assert "institute" not in {v["name"] for v in dashboard.get("templating", {}).get("list", [])}, path
    import yaml

    cfg = yaml.safe_load(_load_collector_config_text())
    assert "resource/drop_metric_institute" not in cfg["service"]["pipelines"]["traces"]["processors"]
    assert "resource/drop_metric_institute" in cfg["service"]["pipelines"]["metrics"]["processors"]


def test_celery_dashboard_lists_execution_metrics_and_focuses_selected_span():
    overview = _load("Supporting Dashboards/service_overview.json")
    operations = next(p for p in overview["panels"] if p["id"] == 9)
    for target in operations["targets"]:
        assert 'normalized_service="celery",span_kind="SPAN_KIND_CONSUMER"' in target["expr"]
        assert 'normalized_service!="celery"' in target["expr"]
    details = _load("Supporting Dashboards/operation_details.json")
    panel = next(p for p in details["panels"] if p["id"] == 301)
    operation = next(v for v in details["templating"]["list"] if v["name"] == "operation")
    assert 'normalized_service="celery",span_kind="SPAN_KIND_CONSUMER"' in operation["query"]
    assert "apply_async" not in operation["query"]
    for transform in panel["transformations"]:
        if transform["id"] == "organize":
            assert not transform["options"]["excludeByName"].get("spanID", False)
    assert any(
        override["matcher"] == {"id": "byName", "options": "spanID"}
        and {"id": "custom.hidden", "value": True} in override["properties"]
        for override in panel["fieldConfig"]["overrides"]
    )


def test_detail_route_options_use_apm_calls_total():
    dashboard = _load("Supporting Dashboards/n_plus_one_detail.json")
    variables = {variable["name"]: variable for variable in dashboard["templating"]["list"]}
    assert "apm_calls_total" in variables["route"]["query"]
    assert variables["route"]["includeAll"] is True
    assert variables["route"]["allValue"] == ".*"
    assert variables["route"]["refresh"] == 2
    assert "${route" not in variables["method"]["query"]


def test_operational_issue_endpoint_queries_apply_route_and_method():
    dashboard = _load("Supporting Dashboards/operational_issues.json")
    variables = {variable["name"] for variable in dashboard["templating"]["list"]}
    assert {"route", "method"} <= variables

    for _, target in _all_targets(dashboard):
        expr = target.get("expr", "")
        if "http_route" in expr:
            assert 'http_route=~`${route:regex}`' in expr
            assert 'http_method=~"${method:regex}"' in expr


def test_operational_repeated_query_threshold_matches_detail_dashboard():
    detail = _load("Supporting Dashboards/n_plus_one_detail.json")
    detail_traces = next(panel for panel in detail["panels"] if panel["id"] == 30)
    assert "count() >= 15" in detail_traces["targets"][0]["query"]

    overview = _load("Supporting Dashboards/operational_issues.json")
    issues_panel = next(panel for panel in overview["panels"] if panel["id"] == 20)
    h_target = next(t for t in issues_panel["targets"] if t.get("refId") == "H")
    assert "count() >= 15" in h_target["query"]
