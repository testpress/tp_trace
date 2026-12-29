"""Evaluate dashboard queries against synthetic sampled/native populations."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml


DASHBOARDS = Path(__file__).resolve().parents[1] / "grafana/dashboards"
FILES = ["service_catalog.json", "Supporting Dashboards/operational_issues.json"]


def panel(filename, panel_id):
    return next(p for p in json.loads((DASHBOARDS / filename).read_text())["panels"] if p["id"] == panel_id)


def expression(filename, panel_id, ref):
    expr = next(t["expr"] for t in panel(filename, panel_id)["targets"] if t["refId"] == ref)
    expr = expr.replace("${operation:doublequote}", json.dumps("GET /test/"))
    return (
        re.sub(r"\$\{[^}]+\}", ".*", expr)
        .replace("$__rate_interval", "5m")
        .replace("$__range_s", "3600")
        .replace("$__range", "1h")
    )


def promtool():
    executable = shutil.which("promtool")
    if not executable:
        pytest.skip("promtool is required for offline PromQL evaluation")
    return executable


def collector_fixture(series):
    """Supply Collector identity/kind labels on synthetic RED populations."""
    result = []
    for item in series:
        item = dict(item)
        name = item["series"]
        if name.startswith(("apm_calls_total{", "apm_duration_milliseconds")):
            labels = []
            if 'instance=' not in name:
                labels.append('instance="collector"')
            if 'normalized_service="django"' in name and 'span_kind=' not in name:
                labels.append('span_kind="SPAN_KIND_SERVER"')
            if labels:
                name = name.replace("{", "{" + ",".join(labels) + ",", 1)
        item["series"] = name
        result.append(item)
    return result


def evaluate(tmp_path, expr, series, expected, interval="1m", eval_time="30m"):
    rules = tmp_path / "recording_rules.yml"
    rules.write_text(
        yaml.safe_dump(
            {
                "groups": [
                    {
                        "name": "apm_1m_rollups",
                        "interval": "1m",
                        "rules": [
                            {
                                "record": "apm:calls:increase1m",
                                "expr": "sum by (project_name, cluster_name, instance, normalized_service, span_kind, error, db_system, db_instance, db_connection_pool) (increase(apm_calls_total[1m]))",
                            },
                            {
                                "record": "apm:duration_milliseconds_bucket:increase1m",
                                "expr": "sum by (le, project_name, cluster_name, instance, normalized_service, span_kind, latency_profile, db_system, db_instance, db_connection_pool) (increase(apm_duration_milliseconds_bucket[1m]))",
                            },
                            {
                                "record": "apm:operation_calls:increase1m",
                                "expr": "sum by (project_name, cluster_name, instance, normalized_service, normalized_operation, span_kind, error, db_instance, db_connection_pool) (increase(apm_calls_total[1m]))",
                            },
                            {
                                "record": "apm:duration_milliseconds_sum:increase1m",
                                "expr": 'sum by (project_name, cluster_name, instance, normalized_service, span_kind, db_system, db_instance, db_connection_pool) (increase(apm_duration_milliseconds_sum{normalized_operation!~"^django\\\\.command\\\\..*"}[1m]))',
                            },
                        ],
                    }
                ]
            }
        )
    )
    fixture = tmp_path / "queries.yml"
    fixture.write_text(
        yaml.safe_dump(
            {
                "rule_files": [str(rules)],
                "evaluation_interval": "1m",
                "tests": [
                    {
                        "interval": interval,
                        "input_series": collector_fixture(series),
                        "promql_expr_test": [{"expr": expr, "eval_time": eval_time, "exp_samples": expected}],
                    }
                ],
            }
        )
    )
    result = subprocess.run([promtool(), "test", "rules", str(fixture)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def evaluate_rollups(tmp_path, expr, series, expected, eval_time="180h"):
    """Evaluate a PromQL expression directly against pre-recorded 1m rollup series."""
    fixture = tmp_path / "baseline_queries.yml"
    fixture.write_text(
        yaml.safe_dump(
            {
                "rule_files": [],
                "evaluation_interval": "1m",
                "tests": [
                    {
                        "interval": "1m",
                        "input_series": series,
                        "promql_expr_test": [{"expr": expr, "eval_time": eval_time, "exp_samples": expected}],
                    }
                ],
            }
        )
    )
    result = subprocess.run([promtool(), "test", "rules", str(fixture)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def _sparse_series(points, total_minutes=10800):
    """Build promtool RLE values string from {minute: value} with '_' for missing minutes.

    In promtool's series parser, `_xN` emits exactly N missing samples (unlike `VxN`, which emits N+1).
    """
    tokens = []
    prev = 0
    for minute in sorted(points):
        gap = minute - prev
        if gap == 1:
            tokens.append("_")
        elif gap > 1:
            tokens.append(f"_x{gap}")
        tokens.append(str(points[minute]))
        prev = minute + 1
    if prev <= total_minutes:
        tail = total_minutes - prev + 1
        tokens.append("_" if tail == 1 else f"_x{tail}")
    return " ".join(tokens)


def _baseline_expr(panel_id, ref_id, service="django"):
    expr = expression("Supporting Dashboards/service_overview.json", panel_id, ref_id)
    suffix = " or (vector(0)/vector(0))"
    if expr.endswith(suffix):
        expr = expr[: -len(suffix)]
        if expr.startswith("(") and expr.endswith(")"):
            expr = expr[1:-1]
    return (
        expr.replace("${cluster:regex}", ".*")
        .replace("${server:regex}", ".*")
        .replace("${db_instance:regex}", ".*")
        .replace("${service:regex}", service)
        .replace("${project:regex}", ".*")
        .replace('instance=~`.*`', 'instance=~".*"')
    )


def test_all_migrated_dashboard_queries_parse(tmp_path):
    rules = []
    for path in DASHBOARDS.rglob("*.json"):
        filename = str(path.relative_to(DASHBOARDS))
        dashboard = json.loads((DASHBOARDS / filename).read_text())
        for item in dashboard.get("panels", []):
            for target in item.get("targets", []):
                if "apm_calls_total" in target.get("expr", "") or "apm_duration_milliseconds" in target.get("expr", ""):
                    rules.append(
                        {
                            "record": "review_query_" + str(len(rules)),
                            "expr": expression(filename, item["id"], target["refId"]),
                        }
                    )
    fixture = tmp_path / "rules.yml"
    fixture.write_text(yaml.safe_dump({"groups": [{"name": "dashboard_queries", "rules": rules}]}))
    result = subprocess.run([promtool(), "check", "rules", str(fixture)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("native_errors", [False, True])
def test_collector_errors_ignore_obsolete_native_population(tmp_path, native_errors):
    labels = 'project_name="test",cluster_name="dev",institute_subdomain="demo",normalized_service="django",span_kind="SPAN_KIND_SERVER",http_route="/test/",http_method="GET"'
    series = [
        {
            "series": "calls_total{" + labels + ',worker_id="host:1",metric_source="tp_trace_sdk",error="false"}',
            "values": "0+100x31",
        },
        {
            "series": "apm_calls_total{" + labels + ',instance="collector",span_name="GET /test/",error="true"}',
            "values": "0+10x31",
        },
    ]
    if native_errors:
        series.append(
            {
                "series": "calls_total{" + labels + ',worker_id="host:1",metric_source="tp_trace_sdk",error="true"}',
                "values": "0+1x31",
            }
        )
    evaluate(tmp_path, expression(FILES[1], 11, "A"), series, [{"labels": "{}", "value": 1}])


def test_collector_error_ratio_without_native_metrics(tmp_path):
    labels = 'project_name="test",cluster_name="dev",institute_subdomain="demo",normalized_service="django",span_kind="SPAN_KIND_SERVER",http_route="/test/",http_method="GET",instance="collector",error="true"'
    evaluate(
        tmp_path,
        expression(FILES[1], 11, "A"),
        [
            {"series": "apm_calls_total{" + labels + "}", "values": "0+10x31"},
        ],
        [{"labels": "{}", "value": 1}],
    )


def test_catalog_uses_collector_errors_despite_old_native_requests(tmp_path):
    labels = 'project_name="test",cluster_name="dev",institute_subdomain="demo",normalized_service="django",span_kind="SPAN_KIND_SERVER"'
    expr = expression(FILES[0], 5, "B")
    evaluate(
        tmp_path,
        f"count(({expr}) > 0) or vector(0)",
        [
            {"series": "calls_total{" + labels + ',worker_id="host:1",error="false"}', "values": "0+25x121"},
            {"series": "apm_calls_total{" + labels + ',instance="collector",error="true"}', "values": "0+2.5x121"},
        ],
        [{"labels": "{}", "value": 1}],
        interval="15s",
    )


def test_sampled_dependency_latency_warning_survives_unsampled_request_volume(tmp_path):
    labels = (
        'project_name="test",cluster_name="dev",institute_subdomain="demo",instance="collector",db_system="postgresql"'
    )
    series = [
        {"series": "apm_duration_milliseconds_bucket{" + labels + ',le="100"}', "values": "0+1x25 25+0x5"},
        {"series": "apm_duration_milliseconds_bucket{" + labels + ',le="1000"}', "values": "0+1x31"},
        {"series": "apm_duration_milliseconds_bucket{" + labels + ',le="+Inf"}', "values": "0+1x31"},
        {"series": "apm_duration_milliseconds_sum{" + labels + "}", "values": "0+100x31"},
    ]
    native = 'project_name="test",cluster_name="dev",institute_subdomain="demo",normalized_service="django",span_kind="SPAN_KIND_SERVER",worker_id="host:1"'
    for boundary in ["1000", "+Inf"]:
        series.append(
            {"series": "apm_duration_milliseconds_bucket{" + native + ',le="' + boundary + '"}', "values": "0+10000x31"}
        )
    series.append({"series": "apm_duration_milliseconds_sum{" + native + "}", "values": "0+10000000x31"})
    evaluate(tmp_path, expression(FILES[1], 20, "A"), series, [{"labels": '{cluster_name="dev", issue="A", project_name="test"}', "value": 954.9999999999999}])


def test_collector_dependency_latency_warning(tmp_path):
    labels = 'project_name="test",cluster_name="dev",institute_subdomain="demo",db_system="postgresql"'
    series = [
        {"series": "apm_duration_milliseconds_bucket{" + labels + ',le="100"}', "values": "0+1x25 25+0x5"},
        {"series": "apm_duration_milliseconds_bucket{" + labels + ',le="1000"}', "values": "0+1x31"},
        {"series": "apm_duration_milliseconds_bucket{" + labels + ',le="+Inf"}', "values": "0+1x31"},
        {"series": "apm_duration_milliseconds_sum{" + labels + "}", "values": "0+100x31"},
    ]
    evaluate(tmp_path, expression(FILES[1], 20, "A"), series, [{"labels": '{cluster_name="dev", issue="A", project_name="test"}', "value": 954.9999999999999}])


def test_dependency_chart_reports_all_span_latency_instead_of_request_share():
    item = panel(FILES[0], 10)
    assert item["fieldConfig"]["defaults"]["unit"] == "ms"
    assert item["fieldConfig"]["defaults"]["custom"]["stacking"]["mode"] == "none"
    assert "All Recorded Spans" in item["title"]
    for target in item["targets"]:
        assert "histogram_quantile(0.95" in target["expr"]
        assert "apm_duration_milliseconds_bucket" in target["expr"]
    for filename, panel_id in [(FILES[0], 160), (FILES[1], 20)]:
        assert not any(t["refId"].endswith("_contrib") for t in panel(filename, panel_id)["targets"])


def test_catalog_total_calls_handles_single_sample_and_flat_new_workers(tmp_path):
    labels = 'project_name="test",cluster_name="dev",institute_subdomain="demo",normalized_service="django"'
    series = [
        {"series": "apm_calls_total{" + labels + ',instance="collector-1"}', "values": "_x59 1"},
        {"series": "apm_calls_total{" + labels + ',instance="collector-2"}', "values": "_x50 5x10"},
        {"series": "apm_calls_total{" + labels + ',instance="collector-3"}', "values": "20x61"},
    ]
    expr = expression(FILES[0], 5, "D")
    fixture = tmp_path / "catalog_total_calls.yml"
    fixture.write_text(
        yaml.safe_dump(
            {
                "rule_files": [],
                "evaluation_interval": "1m",
                "tests": [
                    {
                        "interval": "1m",
                        "input_series": collector_fixture(series),
                        "promql_expr_test": [
                            {
                                "expr": expr,
                                "eval_time": "60m",
                                "exp_samples": [{"labels": '{ServiceKey="django-"}', "value": 0}],
                            }
                        ],
                    }
                ],
            }
        )
    )
    result = subprocess.run([promtool(), "test", "rules", str(fixture)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_catalog_total_calls_handles_counter_resets(tmp_path):
    labels = 'project_name="test",cluster_name="dev",institute_subdomain="demo",normalized_service="django"'
    series = [
        {"series": "apm_calls_total{" + labels + ',instance="restarted"}', "values": "_x10 10 0 2 5x47"},
    ]
    expr = expression(FILES[0], 5, "D")
    fixture = tmp_path / "catalog_resets.yml"
    fixture.write_text(
        yaml.safe_dump(
            {
                "rule_files": [],
                "evaluation_interval": "1m",
                "tests": [
                    {
                        "interval": "1m",
                        "input_series": collector_fixture(series),
                        "promql_expr_test": [
                            {
                                "expr": expr,
                                "eval_time": "60m",
                                "exp_samples": [{"labels": '{ServiceKey="django-"}', "value": 5.05}],
                            }
                        ],
                    }
                ],
            }
        )
    )
    result = subprocess.run([promtool(), "test", "rules", str(fixture)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_service_overview_and_n_plus_one_total_calls_handle_new_workers(tmp_path):
    def prep_expr(filename, panel_id, ref):
        expr = next(t["expr"] for t in panel(filename, panel_id)["targets"] if t["refId"] == ref)
        return (
        re.sub(r"\$\{[^}]+\}", ".*", expr)
        .replace("$__rate_interval", "5m")
        .replace("$__range_s", "3600")
        .replace("$__range", "1h")
    )

    expr_overview = prep_expr("Supporting Dashboards/service_overview.json", 9, "B")
    expr_n1 = prep_expr("Supporting Dashboards/n_plus_one_detail.json", 10, "A")
    labels = 'normalized_service="django",project_name="test",cluster_name="dev",institute_subdomain="demo",normalized_operation="GET /test/"'
    series = [
        {
            "series": "apm_calls_total{"
            + labels
            + ',worker_id="w1",metric_source="tp_trace_sdk",instance="host:1",http_method="GET",http_route=".*",span_kind="SPAN_KIND_SERVER"}',
            "values": "_x59 3",
        },
    ]
    fixture = tmp_path / "overview_and_n1.yml"
    fixture.write_text(
        yaml.safe_dump(
            {
                "rule_files": [],
                "evaluation_interval": "1m",
                "tests": [
                    {
                        "interval": "1m",
                        "input_series": collector_fixture(series),
                        "promql_expr_test": [
                            {
                                "expr": expr_overview,
                                "eval_time": "60m",
                                "exp_samples": [{"labels": '{normalized_operation="GET /test/"}', "value": 3}],
                            },
                            {"expr": expr_n1, "eval_time": "60m", "exp_samples": [{"labels": "{}", "value": 3}]},
                        ],
                    }
                ],
            }
        )
    )
    result = subprocess.run([promtool(), "test", "rules", str(fixture)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_variable_queries_parse_and_resolve_single_samples(tmp_path):
    dashboards = [
        "Supporting Dashboards/service_overview.json",
        "Supporting Dashboards/operation_details.json",
        "Supporting Dashboards/service_errors.json",
    ]
    rules = []
    for rel in dashboards:
        d = json.loads((DASHBOARDS / rel).read_text())
        for v in d.get("templating", {}).get("list", []):
            query = v.get("query", "")
            if isinstance(query, str) and query.startswith("query_result(") and query.endswith(")"):
                inner = query[len("query_result(") : -1]
                expr = re.sub(r"\$\{[^}]+\}", ".*", inner).replace("$__range", "1h").replace("$__rate_interval", "5m")
                rules.append({"record": f"var_query_{len(rules)}", "expr": expr})

    # Validate all variable query rules parse
    rule_fixture = tmp_path / "var_rules.yml"
    rule_fixture.write_text(yaml.safe_dump({"groups": [{"name": "var_queries", "rules": rules}]}))
    res = subprocess.run([promtool(), "check", "rules", str(rule_fixture)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr

    # Test single-sample resolution for service and operation dropdowns across dashboards
    def prep_var_expr(rel, var_name):
        d_json = json.loads((DASHBOARDS / rel).read_text())
        target_var = next(v for v in d_json["templating"]["list"] if v["name"] == var_name)
        query = target_var["query"]
        if query.startswith("query_result(") and query.endswith(")"):
            inner = query[len("query_result(") : -1]
        elif query.startswith("label_values(") and query.endswith(")"):
            args = query[len("label_values(") : -1]
            selector, label = args.rsplit(",", 1)
            inner = f"count by ({label.strip()}) ({selector.strip()})"
        else:
            inner = query
        return re.sub(r"\$\{[^}]+\}", ".*", inner).replace("$__range", "1h")

    expr_so_service = prep_var_expr("Supporting Dashboards/service_overview.json", "service")
    expr_od_service = prep_var_expr("Supporting Dashboards/operation_details.json", "service")
    expr_od_operation = prep_var_expr("Supporting Dashboards/operation_details.json", "operation")
    expr_se_service = prep_var_expr("Supporting Dashboards/service_errors.json", "service")

    labels = 'normalized_service="django",project_name="test",cluster_name="dev",institute_subdomain="demo",normalized_operation="GET /test/"'
    eval_fixture = tmp_path / "var_eval.yml"
    eval_fixture.write_text(
        yaml.safe_dump(
            {
                "rule_files": [],
                "evaluation_interval": "1m",
                "tests": [
                    {
                        "interval": "1m",
                        "input_series": collector_fixture([{"series": "apm_calls_total{" + labels + "}", "values": "_x59 1"}]),
                        "promql_expr_test": [
                            {
                                "expr": expr_so_service,
                                "eval_time": "60m",
                                "exp_samples": [{"labels": '{normalized_service="django"}', "value": 1}],
                            },
                            {
                                "expr": expr_od_service,
                                "eval_time": "60m",
                                "exp_samples": [{"labels": '{normalized_service="django"}', "value": 1}],
                            },
                            {
                                "expr": expr_od_operation,
                                "eval_time": "60m",
                                "exp_samples": [{"labels": '{normalized_operation="GET /test/"}', "value": 1}],
                            },
                            {
                                "expr": expr_se_service,
                                "eval_time": "60m",
                                "exp_samples": [{"labels": '{normalized_service="django"}', "value": 1}],
                            },
                        ],
                    }
                ],
            }
        )
    )
    res = subprocess.run([promtool(), "test", "rules", str(eval_fixture)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stdout + res.stderr


def test_all_explore_urls_expand_to_valid_json():
    import urllib.parse

    for p in DASHBOARDS.rglob("*.json"):
        content = p.read_text()
        d = json.loads(content)

        def check_urls(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k == "url" and isinstance(v, str) and "/explore?left=" in v:
                        test_v = v.replace("${__from}", "now-1h").replace("${__to}", "now").replace("${DS_TEMPO}", "tempo")
                        test_v = test_v.replace("${service:raw}", "django").replace("${operation:raw}", "GET /test/")
                        test_v = test_v.replace("${project:regex}", ".*").replace("${cluster:regex}", ".*")
                        test_v = test_v.replace("${method:regex}", "GET").replace("${route:raw}", "/test/")
                        test_v = test_v.replace("${__value.raw}", "1234567890abcdef")
                        test_v = test_v.replace("${__data.fields.spanID}", "0123456789abcdef")
                        qs = urllib.parse.parse_qs(test_v.split("?")[1])
                        left_json = qs["left"][0]
                        parsed = json.loads(left_json)
                        if isinstance(parsed, dict):
                            assert parsed["datasource"] == "tempo"
                            assert parsed["queries"][0]["query"] == "1234567890abcdef"
                            # Older Tempo editors have no standalone Trace ID mode.
                            # TraceQL recognizes a bare trace ID and fetches the full trace.
                            assert parsed["queries"][0]["queryType"] == "traceql"
                            assert parsed["panelsState"]["trace"]["spanId"] == "0123456789abcdef"
                            assert parsed["range"] == {"from": "now-1h", "to": "now"}
                        else:
                            assert isinstance(parsed, list), f"Expected Explore state in {p.name}"
                    else:
                        check_urls(v)
            elif isinstance(obj, list):
                for item in obj:
                    check_urls(item)

        check_urls(d)


@pytest.mark.parametrize("values", ["_x28 1 1", "_x28 0 1"])
def test_n_plus_one_counts_sparse_workers_and_excludes_colliding_legacy_stream(tmp_path, values):
    labels = (
        'project_name="test",cluster_name="dev",normalized_service="django",'
        'metric_source="tp_trace_sdk",instance="host",http_method="GET",'
        'http_route=".*"'
    )
    series = []
    for worker in range(12):
        series.append(
            {
                "series": "apm_calls_total{" + labels + ',span_kind="SPAN_KIND_SERVER",worker_id="w%d"}' % worker,
                "values": values,
            }
        )
        if worker < 6:
            series.append(
                {
                    "series": "apm_repeated_query_affected_requests_total{" + labels + ',worker_id="w%d"}' % worker,
                    "values": values,
                }
            )
    # Pre-fix exports from multiple workers collided here; resets manufacture requests.
    series.append(
        {
            "series": "apm_repeated_query_affected_requests_total{" + labels + "}",
            "values": "0 10 1 10 1 10 1 10 1 10 1 10 1 10 1 10 1 10 1 10 1 10 1 10 1 10 1 10 1 10 1",
        }
    )
    dashboard = json.loads((DASHBOARDS / "Supporting Dashboards/n_plus_one_detail.json").read_text())
    for title, expected in [("Total Requests", 12)]:
        item = next(p for p in dashboard["panels"] if p.get("title") == title)
        evaluate(
            tmp_path,
            expression("Supporting Dashboards/n_plus_one_detail.json", item["id"], "A"),
            series,
            [{"labels": "{}", "value": expected}],
        )


@pytest.mark.parametrize(
    "panel_id,ref,expected",
    [
        (201, "A", 1 / 60),
        (201, "B", 1 / 60),
        (202, "A", 1 / 60),
        (203, "A", 0.05),
        (204, "A", 1 / 60),
        (204, "B", 1 / 60),
    ],
)
def test_operation_graphs_handle_one_minute_exports(tmp_path, panel_id, ref, expected):
    """Grafana's min step must keep rate windows above the SDK export cadence."""
    target = next(
        t for t in panel("Supporting Dashboards/operation_details.json", panel_id)["targets"] if t["refId"] == ref
    )
    # At a short dashboard range Grafana's display interval is 15 seconds.
    # $__rate_interval = max(display interval + min step, 4 * min step).
    # When target interval is omitted, Grafana uses datasource timeInterval (1m).
    min_step = 60 if target.get("interval") in (None, "1m") else 15
    rate_window = "{}s".format(max(15 + min_step, 4 * min_step))
    expr = target["expr"].replace("${operation:doublequote}", '"GET /test/"')
    expr = re.sub(r"\$\{[^}]+\}", ".*", expr)
    expr = expr.replace("$__rate_interval", rate_window).replace("$__interval", "15s")
    labels = (
        'project_name="test",cluster_name="dev",normalized_service="django",'
        'normalized_operation="GET /test/",metric_source="tp_trace_sdk",'
        'instance="collector",worker_id="w1",span_kind="SPAN_KIND_SERVER",'
        'error="true",http_status_code="500"'
    )
    # OTLP exports once per minute; there are no intervening scrape samples.
    values = " ".join(str(i // 4) if i % 4 == 0 else "_" for i in range(121))
    series = [{"series": "apm_calls_total{" + labels + "}", "values": values}]
    for le in ["100", "+Inf"]:
        series.append({"series": "apm_duration_milliseconds_bucket{" + labels + ',le="' + le + '"}', "values": values})
    result_labels = '{http_status_code="500",status_label="HTTP 500"}' if panel_id == 202 else "{}"
    evaluate(
        tmp_path,
        "round((" + expr + "), 0.000001)",
        series,
        [{"labels": result_labels, "value": round(expected, 6)}],
        interval="15s",
    )


@pytest.mark.parametrize("panel_id,expected", [(6, 1.25), (7, 20), (10, 1.25)])
def test_service_graphs_preserve_recent_error_spike(tmp_path, panel_id, expected):
    target = panel("Supporting Dashboards/service_overview.json", panel_id)["targets"][0]
    min_step = 60 if target.get("interval") in (None, "1m") else 15
    expr = re.sub(r"\$\{[^}]+\}", ".*", target["expr"])
    expr = expr.replace("$__range", "1h").replace("$__rate_interval", str(max(15 + min_step, 4 * min_step)) + "s")
    expr = expr.replace('instance=~`.*`', 'instance=~".*"')
    if panel_id in (7, 10):
        # Panels 7 and 10 reuse apm:calls:increase1m over a 5m window (eval_time=30m -> (25m, 30m]).
        # Minutes 26..30 have 5*60 = 300 false calls and minutes 29..30 have 2*60 = 120 true calls (420 total):
        #   - Panel 7 (Error Rate %): 120 / 420 * 100 = 28.571429%
        #   - Panel 10 (Hits/s): 420 / 300 = 1.4 req/s
        base = (
            'project_name="test",cluster_name="dev",normalized_service="django",'
            'instance="collector",span_kind="SPAN_KIND_SERVER"'
        )
        false_pts = {m: 60 for m in range(26, 31)}
        true_pts = {29: 60, 30: 60}
        rollup_series = [
            {"series": f'apm:calls:increase1m{{{base},error="false"}}', "values": _sparse_series(false_pts, total_minutes=30)},
            {"series": f'apm:calls:increase1m{{{base},error="true"}}', "values": _sparse_series(true_pts, total_minutes=30)},
        ]
        exp_rollup = (120 / 420) * 100 if panel_id == 7 else 420 / 300
        evaluate_rollups(
            tmp_path,
            "round((" + expr + "), 0.000001)",
            rollup_series,
            [{"labels": "{}", "value": round(exp_rollup, 6)}],
            eval_time="30m",
        )
        return
    labels = (
        'project_name="test",cluster_name="dev",normalized_service="django",'
        'normalized_operation="GET /test/",metric_source="tp_trace_sdk",'
        'instance="collector",worker_id="w1",span_kind="SPAN_KIND_SERVER"'
    )
    series = [
        {"series": "apm_calls_total{" + labels + ',error="false"}', "values": "0+60x30"},
        {"series": "apm_calls_total{" + labels + ',error="true"}', "values": "0x27 60x2"},
    ]
    evaluate(tmp_path, "round((" + expr + "), 0.000001)", series, [{"labels": "{}", "value": expected}])


def test_collector_monitoring_breaks_down_components_without_inventing_budgets(tmp_path):
    components = panel("Supporting Dashboards/telemetry_pipeline.json", 403)
    assert components["title"] == "Cardinality Utilization by Collector"
    targets = {t["refId"] for t in components["targets"]}
    assert targets == {"Utilization"}
    labels = 'collector_alias="c1",service_name="testpress",project_name="testpress",cluster_name="prod"'
    series = [
        {"series": 'apm_calls_total{' + labels + ',normalized_service="django",normalized_operation="GET /courses",error="false"}', "values": "0+60x31"},
        {"series": 'apm_calls_total{' + labels + ',normalized_service="django",normalized_operation="GET /courses",error="true"}', "values": "0+60x31"},
        {"series": 'apm_calls_total{' + labels + ',normalized_service="postgres",normalized_operation="SELECT courses"}', "values": "0+60x31"},
        # Real Collector overflow loses the component dimensions; never
        # attribute it to Django or PostgreSQL using a fabricated label.
        {"series": 'apm_calls_total{' + labels + ',otel_metric_overflow="true"}', "values": "0+120x31"},
        {"series": 'apm_calls_total{collector_alias="c2",service_name="testpress",project_name="testpress",cluster_name="prod",normalized_service="django"}', "values": "0+60x31"},
        {"series": 'apm_cardinality_grouping_total{' + labels + ',normalized_service="django",scope="repeated_queries",cause="repeated_query_series_limit"}', "values": "0+60x31"},
    ]
    def result(service, collector, value):
        return {"labels": '{collector_alias="' + collector + '",normalized_service="' + service + '"}', "value": value}

    evaluate(tmp_path, expression("Supporting Dashboards/telemetry_pipeline.json", 403, "Utilization"), series, [
        result("django", "c1", 0.04), result("postgres", "c1", 0.02), result("django", "c2", 0.02),
    ])
    transform_ids = [t["id"] for t in components["transformations"]]
    assert "groupingToMatrix" in transform_ids
    assert "renameByRegex" in transform_ids
    assert components["fieldConfig"]["defaults"]["unit"] == "percent"
    assert components["fieldConfig"]["defaults"]["custom"]["cellOptions"]["type"] == "color-background"





def test_collector_monitoring_distinguishes_grouping_from_stream_cap_drops(tmp_path):
    """Verify Collector Monitoring distinguishes SDK grouping from collector drops."""
    p10 = next(p for p in json.loads((DASHBOARDS / "Supporting Dashboards/telemetry_pipeline.json").read_text())["panels"] if p["id"] == 10)
    t_sdk = next(t for t in p10["targets"] if t.get("refId") == "SDK_Grouping")
    t_col = next(t for t in p10["targets"] if t.get("refId") == "Stream_Drops")
    expr_sdk = re.sub(r"\$\{[^}]+\}", ".*", t_sdk["expr"]).replace("$__rate_interval", "5m")
    expr_col = re.sub(r"\$\{[^}]+\}", ".*", t_col["expr"]).replace("$__rate_interval", "5m")

    series = [
        {
            "series": 'apm_cardinality_grouping_total{collector_alias="dev",server_address="127.0.0.1",project_name="test",cluster_name="dev",normalized_service="django",scope="route",cause="route_limit",worker_id="w1"}',
            "values": "0+60x31",
        },
        {
            "series": 'otelcol_deltatocumulative_dropped_datapoints{collector_alias="dev",server_address="127.0.0.1",instance="dev-collector"}',
            "values": "0+120x31",
        },
    ]

    # Evaluate SDK grouping expression (60/60 = 1 req/s)
    evaluate(
        tmp_path,
        expr_sdk.replace(" or (0 * max by (server_address, collector_alias) ({__name__=~\"otelcol_process_uptime(_seconds)?_total\",collector_alias=~\".*\"}))", ""),
        series,
        [{"labels": '{collector_alias="dev",server_address="127.0.0.1"}', "value": 1}],
    )

    # Evaluate Collector stream-cap drop expression (120/60 = 2 req/s)
    evaluate(
        tmp_path,
        expr_col.replace(" or (0 * max by (server_address, collector_alias) ({__name__=~\"otelcol_process_uptime(_seconds)?_total\",collector_alias=~\".*\"}))", ""),
        series,
        [{"labels": '{collector_alias="dev",server_address="127.0.0.1"}', "value": 2}],
    )


def test_collector_status_reports_up_state(tmp_path):
    """Verify that a collector reports UP status based on healthy telemetry."""
    p10 = next(p for p in json.loads((DASHBOARDS / "Supporting Dashboards/telemetry_pipeline.json").read_text())["panels"] if p["id"] == 10)
    t_status = next(t for t in p10["targets"] if t.get("refId") == "Status")
    expr_status = re.sub(r"\$\{[^}]+\}", ".*", t_status["expr"]).replace("$__rate_interval", "5m")

    series = [
        {
            "series": 'up{source="otelcol-telemetry",collector_alias="dev",server_address="127.0.0.1"}',
            "values": "1x31",
        }
    ]

    evaluate(
        tmp_path,
        expr_status,
        series,
        [{"labels": '{collector_alias="dev",server_address="127.0.0.1"}', "value": 1}],
    )



def test_catalog_keeps_zero_error_rows_for_collector_only_services(tmp_path):
    labels = 'project_name="test",cluster_name="dev",institute="demo",instance="collector",normalized_service="postgres",db_system="postgresql",db_instance="defaultdb",error="false",span_kind="SPAN_KIND_CLIENT"'
    evaluate(
        tmp_path, expression(FILES[0], 5, "A"),
        [{"series": "apm_calls_total{" + labels + "}", "values": "0+2.5x121"}],
        [{"labels": '{ServiceKey="postgres-defaultdb",normalized_service="postgres",db_instance="defaultdb"}', "value": 0.08333333333333333}],
        interval="15s",
    )
    evaluate(
        tmp_path, expression(FILES[0], 5, "B"),
        [{"series": "apm_calls_total{" + labels + "}", "values": "0+2.5x121"}],
        [{"labels": "{}", "value": 0}],
        interval="15s",
    )



def test_cardinality_project_filter_and_simple_columns(tmp_path):
    dashboard = json.loads((DASHBOARDS / "Supporting Dashboards/telemetry_pipeline.json").read_text())
    project = next(v for v in dashboard["templating"]["list"] if v["name"] == "project")
    assert not any(p["id"] == 404 for p in dashboard["panels"])
    assert project["includeAll"] and project["multi"]
    assert project["allValue"] == ".*"
    for item in dashboard["panels"]:
        if item["id"] != 403:
            continue
        assert all('project_name=~"${project:regex}"' in t["expr"] for t in item["targets"])
    expr = expression("Supporting Dashboards/telemetry_pipeline.json", 403, "Utilization").replace('project_name=~".*"', 'project_name=~"testpress"')
    series = [
        {"series": 'apm_calls_total{project_name="testpress",collector_alias="dev",normalized_service="django"}', "values": "0+60x31"},
        {"series": 'apm_calls_total{project_name="other",collector_alias="dev",normalized_service="django"}', "values": "0+60x31"},
    ]
    evaluate(tmp_path, expr, series, [{"labels": '{collector_alias="dev",normalized_service="django"}', "value": 0.02}])


def test_pgbouncer_catalog_counts_queries_without_connection_spans(tmp_path):
    labels = 'project_name="test",cluster_name="dev",institute="demo",instance="collector",normalized_service="postgres",db_system="postgresql",db_instance="defaultdb",error="false",span_kind="SPAN_KIND_CLIENT"'
    series = [
        {"series": "apm_calls_total{" + labels + "}", "values": "0+60x31"},
        {"series": "apm_calls_total{" + labels + ',db_connection_pool="pgbouncer"}', "values": "0+120x31"},
        {"series": "apm_calls_total{" + labels.replace('normalized_service="postgres"', 'normalized_service="pgbouncer"') + ',db_connection_pool="pgbouncer"}', "values": "0+5x31"},
    ]
    evaluate(tmp_path, expression(FILES[0], 5, "D"), series, [
        {"labels": '{ServiceKey="PgBouncer"}', "value": 3600},
        {"labels": '{ServiceKey="postgres-defaultdb"}', "value": 5400},
    ])
    catalog = panel(FILES[0], 5)
    organize = next(t for t in catalog["transformations"] if t["id"] == "organize")
    excluded = organize["options"]["excludeByName"]
    for link_field in ("normalized_service", "db_instance", "db_connection_pool"):
        assert not excluded.get(link_field, False)
        override = next(o for o in catalog["fieldConfig"]["overrides"] if o["matcher"]["options"] == link_field)
        assert {"id": "custom.hidden", "value": True} in override["properties"]
    service_override = next(o for o in catalog["fieldConfig"]["overrides"] if o["matcher"]["options"] == "Service")
    links = next(p["value"] for p in service_override["properties"] if p["id"] == "links")
    assert any(
        "var-service=${__data.fields.normalized_service}&var-db_instance=${__data.fields.db_instance}"
        in link["url"]
        for link in links
    )


def test_service_overview_always_includes_all_operations(tmp_path):
    overview = json.loads((DASHBOARDS / "Supporting Dashboards/service_overview.json").read_text())
    assert "operation" not in {v["name"] for v in overview["templating"]["list"]}
    for item in overview["panels"]:
        for target in item.get("targets", []):
            assert "${operation:" not in target.get("expr", "")
    labels = 'project_name="test",cluster_name="dev",institute="demo",instance="collector",normalized_service="django",span_kind="SPAN_KIND_SERVER"'
    series = [
        {"series": 'apm_calls_total{' + labels + ',normalized_operation="GET /test/"}', "values": "0+60x31"},
        {"series": 'apm_calls_total{' + labels + ',normalized_operation="GET /other/"}', "values": "0+120x31"},
    ]
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 6, "A"), series, [{"labels": "{}", "value": 3}])
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 9, "B"), series, [
        {"labels": '{normalized_operation="GET /other/"}', "value": 3600},
        {"labels": '{normalized_operation="GET /test/"}', "value": 1800},
    ])
    # Endpoint drill-downs must still select the clicked operation.
    links = json.dumps(panel("Supporting Dashboards/service_overview.json", 9)["fieldConfig"])
    assert "var-operation=${__data.fields.Operation:percentencode}" in links
    details = json.loads((DASHBOARDS / "Supporting Dashboards/operation_details.json").read_text())
    assert "operation" in {v["name"] for v in details["templating"]["list"]}


def test_operation_details_has_no_institute_control_or_query_dependency():
    dashboard = json.loads((DASHBOARDS / "Supporting Dashboards/operation_details.json").read_text())
    assert "institute" not in {v["name"] for v in dashboard["templating"]["list"]}
    assert "${institute" not in json.dumps(dashboard)
    assert "operation" in {v["name"] for v in dashboard["templating"]["list"]}


def test_operation_table_uses_consumer_kind_not_celery_operation_name(tmp_path):
    labels = 'project_name="test",cluster_name="dev",normalized_operation="renamed.task"'
    series = [
        {"series": 'apm_calls_total{' + labels + ',normalized_service="celery",span_kind="SPAN_KIND_PRODUCER"}', "values": "_x20 100x10"},
        {"series": 'apm_calls_total{' + labels + ',normalized_service="celery",span_kind="SPAN_KIND_CONSUMER"}', "values": "_x20 3x10"},
        {"series": 'apm_calls_total{' + labels + ',normalized_service="other",span_kind="SPAN_KIND_PRODUCER"}', "values": "_x20 5x10"},
    ]
    evaluate(
        tmp_path,
        expression("Supporting Dashboards/service_overview.json", 9, "B"),
        series,
        [{"labels": '{normalized_operation="renamed.task"}', "value": 8}],
    )


def test_service_overview_panels_use_producer_kind_for_celery(tmp_path):
    labels = 'project_name="test",cluster_name="dev",instance="collector",db_connection_pool="default"'
    series = [
        {"series": 'apm_calls_total{' + labels + ',normalized_service="django",span_kind="SPAN_KIND_SERVER"}', "values": "0+120x31"},
        {"series": 'apm_calls_total{' + labels + ',normalized_service="celery",span_kind="SPAN_KIND_PRODUCER"}', "values": "0+6000x31"},
        {"series": 'apm_calls_total{' + labels + ',normalized_service="celery",span_kind="SPAN_KIND_CONSUMER"}', "values": "0+60x31"},
    ]
    # When service is filtered to celery, consumer calls must be ignored and only producer counted.
    expr_celery = expression("Supporting Dashboards/service_overview.json", 6, "A").replace('normalized_service=~".*"', 'normalized_service=~"celery"')
    evaluate(tmp_path, expr_celery, series, [{"labels": "{}", "value": 100}])

    # When service is filtered to django, it evaluates django calls cleanly.
    expr_django = expression("Supporting Dashboards/service_overview.json", 6, "A").replace('normalized_service=~".*"', 'normalized_service=~"django"')
    evaluate(tmp_path, expr_django, series, [{"labels": "{}", "value": 2}])


def test_dependency_share_excludes_celery_and_connection_setup(tmp_path):
    """Exact breakdown shows Django self-time and dependencies summing to 100%."""
    item = panel("Supporting Dashboards/service_overview.json", 11)
    assert item["title"] == "Request time breakdown"
    assert item["fieldConfig"]["defaults"]["unit"] == "percent"
    assert item["fieldConfig"]["defaults"]["custom"]["stacking"]["mode"] == "normal"
    assert item["fieldConfig"]["defaults"]["max"] == 100
    assert {t["refId"] for t in item["targets"]} == {"A", "B", "C", "D", "G", "H"}
    common = 'project_name="test",cluster_name="dev",instance="collector",metric_source="tp_trace_sdk",worker_id="w1"'

    def breakdown(service, value, db_instance="", dependency=None):
        dep = dependency or (f"{service} / {db_instance}" if db_instance else service)
        labels = (
            common
            + f',normalized_service="{service}",db_instance="{db_instance}",db_connection_pool="",dependency="{dep}"'
        )
        return {"series": "apm_request_time_breakdown_milliseconds_total{" + labels + "}", "values": value}

    series = [
        breakdown("django", "0+1500x31"),
        breakdown("postgres", "0+3600x31", db_instance="default"),
        breakdown("redis", "0+900x31"),
    ]
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "A"), series, [
        {"labels": '{db_instance="default",dependency="postgres / default",normalized_service="postgres"}', "value": 60},
    ])
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "B"), series, [
        {"labels": '{dependency="redis",normalized_service="redis"}', "value": 15},
    ])
    for ref in ("C", "D", "G"):
        evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, ref), series, [])
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "H"), series,
             [{"labels": "{}", "value": 25}])
    # A request without dependency calls shows 100% Django self-time.
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "H"), series[:1],
             [{"labels": "{}", "value": 100}])


def test_dependency_share_preserves_aliases_and_normalizes_overlapping_recorded_durations(tmp_path):
    common = 'project_name="test",cluster_name="dev",instance="collector",metric_source="tp_trace_sdk",worker_id="w1"'
    series = [
        {"series": f'apm_request_time_breakdown_milliseconds_total{{{common},normalized_service="django",db_instance="",db_connection_pool="",dependency="django"}}', "values": "0+1200x31"},
    ]
    for service, alias, value in [("postgres", "default", 2400), ("postgres", "slave1", 2400),
                                  ("aws-s3", "", 600), ("aws-sqs", "", 300), ("grpc-api", "", 1200)]:
        dep = f"{service} / {alias}" if alias else service
        labels = f'{common},normalized_service="{service}",db_instance="{alias}",db_connection_pool="",dependency="{dep}"'
        series.append({"series": "apm_request_time_breakdown_milliseconds_total{" + labels + "}", "values": f"0+{value}x31"})

    total = 1200 + 2400 + 2400 + 600 + 300 + 1200
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "A"), series, [
        {"labels": '{db_instance="default",dependency="postgres / default",normalized_service="postgres"}', "value": 100 * 2400 / total},
        {"labels": '{db_instance="slave1",dependency="postgres / slave1",normalized_service="postgres"}', "value": 100 * 2400 / total},
    ])
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "D"), series, [
        {"labels": '{dependency="aws-s3",normalized_service="aws-s3"}', "value": 100 * 600 / total},
        {"labels": '{dependency="aws-sqs",normalized_service="aws-sqs"}', "value": 100 * 300 / total},
    ])
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "G"), series, [
        {"labels": '{dependency="grpc-api",normalized_service="grpc-api"}', "value": 100 * 1200 / total},
    ])
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "H"), series, [
        {"labels": "{}", "value": 100 * 1200 / total},
    ])


def test_dependency_span_time_hides_inactive_series_without_fabricating_self_time(tmp_path):
    series = [{"series": 'apm_request_time_breakdown_milliseconds_total{project_name="test",cluster_name="dev",instance="collector",metric_source="tp_trace_sdk",worker_id="w1",normalized_service="postgres",db_instance="idle",db_connection_pool="",dependency="postgres / idle"}', "values": "100+0x31"}]
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "A"), series, [])
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "B"), [], [])


def test_dependency_share_hides_panel_when_non_django_service_selected(tmp_path):
    common = 'project_name="test",cluster_name="dev",instance="collector",metric_source="tp_trace_sdk",worker_id="w1"'
    series = [
        {"series": f'apm_request_time_breakdown_milliseconds_total{{{common},normalized_service="django",db_instance="",db_connection_pool="",dependency="django"}}', "values": "0+1500x31"},
        {"series": f'apm_request_time_breakdown_milliseconds_total{{{common},normalized_service="postgres",db_instance="default",db_connection_pool="",dependency="postgres / default"}}', "values": "0+3600x31"},
    ]
    for ref in ("A", "B", "C", "D", "G", "H"):
        expr = expression("Supporting Dashboards/service_overview.json", 11, ref).replace(
            'normalized_service=~".*"', 'normalized_service=~"postgres"'
        )
        evaluate(tmp_path, expr, series, [])


def test_dependency_share_falls_back_to_span_duration_when_breakdown_metric_absent(tmp_path):
    common = 'project_name="test",cluster_name="dev",instance="collector"'
    legacy_series = [
        {"series": f'apm_duration_milliseconds_sum{{{common},normalized_service="django",normalized_operation="GET /",span_kind="SPAN_KIND_SERVER",db_connection_pool="",db_instance=""}}', "values": "0+1500x121"},
        {"series": f'apm_duration_milliseconds_sum{{{common},normalized_service="postgres",normalized_operation="SELECT",span_kind="SPAN_KIND_CLIENT",db_connection_pool="",db_instance="default"}}', "values": "0+600x121"},
        {"series": f'apm_duration_milliseconds_sum{{{common},normalized_service="redis",normalized_operation="GET",span_kind="SPAN_KIND_CLIENT",db_connection_pool="",db_instance=""}}', "values": "0+150x121"},
    ]
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "A"), legacy_series, [
        {"labels": '{db_instance="default",dependency="postgres / default",normalized_service="postgres"}', "value": 40},
    ], interval="15s")
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "H"), legacy_series, [
        {"labels": "{}", "value": 50},
    ], interval="15s")
    # Once breakdown metrics are present, a dependency with zero breakdown calls must not fall back to legacy metrics.
    mixed_series = legacy_series + [
        {"series": f'apm_request_time_breakdown_milliseconds_total{{{common},metric_source="tp_trace_sdk",worker_id="w1",normalized_service="django",db_instance="",db_connection_pool="",dependency="django"}}', "values": "0+1500x121"},
    ]
    evaluate(tmp_path, expression("Supporting Dashboards/service_overview.json", 11, "B"), mixed_series, [], interval="15s")


@pytest.mark.parametrize("selected, expected", [("server-a", 2), ("server-b", 7), ("server-a|server-b", 9), (".*", 9)])
def test_service_server_selection_isolates_collectors(tmp_path, selected, expected):
    expr = expression("Supporting Dashboards/service_overview.json", 6, "A").replace(
        'instance=~`.*`', 'instance=~`' + selected + '`'
    )
    labels = (
        'project_name="test",cluster_name="dev",normalized_service="django",span_kind="SPAN_KIND_SERVER",error="true"'
    )
    evaluate(
        tmp_path,
        expr,
        [
            {"series": "apm_calls_total{" + labels + ',instance="server-a"}', "values": "0+120x31"},
            {"series": "apm_calls_total{" + labels + ',instance="server-b"}', "values": "0+420x31"},
        ],
        [{"labels": "{}", "value": expected}],
    )


def _dashboard_variables(dashboard: dict) -> list[dict]:
    if dashboard.get("apiVersion") == "dashboard.grafana.app/v2":
        result = []
        for entry in dashboard.get("spec", {}).get("variables", []):
            spec = dict(entry.get("spec", {}))
            if not isinstance(spec.get("query"), str):
                spec["query"] = spec.get("definition") or (
                    spec.get("query", {}).get("spec", {}).get("__legacyStringValue", "")
                )
            result.append(spec)
        return result
    return dashboard.get("templating", {}).get("list", [])


def _dashboard_panels(dashboard: dict) -> list[dict]:
    if dashboard.get("apiVersion") == "dashboard.grafana.app/v2":
        panels = []
        for el in dashboard.get("spec", {}).get("elements", {}).values():
            if el.get("kind") != "Panel":
                continue
            spec = dict(el.get("spec", {}))
            spec.setdefault(
                "targets",
                [
                    q.get("spec", {}).get("query", {}).get("spec", {})
                    for q in spec.get("data", {}).get("spec", {}).get("queries", [])
                ],
            )
            panels.append(spec)
        return panels
    return dashboard.get("panels", [])


def test_apm_dashboards_scope_metrics_and_links_by_server():
    dashboards = []
    for path in DASHBOARDS.rglob("*.json"):
        dashboard = json.loads(path.read_text())
        variables = _dashboard_variables(dashboard)
        if not any(v["name"] == "cluster" for v in variables):
            continue
        dashboards.append(path)
        server = next(v for v in variables if v["name"] == "server")
        assert server["label"] == "Server"
        assert server["multi"] and server["includeAll"] and server["allValue"] == ".*"
        assert "${project:regex}" in server["query"] and "${cluster:regex}" in server["query"]
        assert server["query"].endswith(", instance)")
        for variable in variables:
            if variable["name"] in ("project", "cluster", "server"):
                assert "${server:" not in variable["query"]
        panels = _dashboard_panels(dashboard)
        for item in panels:
            for target in item.get("targets", []):
                expr = target.get("expr", "")
                if "apm_" in expr:
                    # Expand templates before splitting PromQL selectors at braces.
                    expanded = re.sub(r"\$\{[^}]+\}", ".*", expr)
                    selectors = re.findall(r"\bapm_\w+\{([^}]+)\}", expanded)
                    assert selectors
                    assert all('instance=~`.*`' in selector for selector in selectors)
                if target.get("queryType") == "traceql":
                    assert "not filtered by Server" in item["description"]
        serialized = json.dumps(dashboard)
        # Issue links use the row's cluster rather than the dashboard-wide selection.
        row_cluster_links = serialized.count("${__data.fields.cluster_name:percentencode}")
        issue_helpers = sum(
            "encodeURIComponent(row.cluster_name" in panel.get("options", {}).get("helpers", "")
            for panel in panels
        )
        assert serialized.count("${server:queryparam}") == (
            serialized.count("${cluster:queryparam}") + row_cluster_links + issue_helpers
        )
    assert len(dashboards) == 7


@pytest.mark.parametrize("selected", [["37.27.120.204"], ["app.example.com:8000", "37.27.120.204"], None])
def test_server_filter_uses_prometheus_escaping(tmp_path, selected):
    # Grafana produces regex escapes such as \. for dotted server names.
    # Do not assume a second escaping pass by the datasource: PromQL raw
    # strings must preserve these backslashes through parsing.
    regex = ".*" if selected is None else "(" + "|".join(
        re.sub(r"([.\\+*?\[\]{}()^$|])", r"\\\1", value) for value in selected
    ) + ")"
    rules = []
    for path in DASHBOARDS.rglob("*.json"):
        dashboard = json.loads(path.read_text())
        for item in dashboard.get("panels", []):
            for target in item.get("targets", []):
                expr = target.get("expr", "")
                if "${server" not in expr:
                    continue
                expr = expr.replace("${server:regex}", regex)
                expr = expr.replace("${server}", regex)
                expr = expr.replace("${operation:doublequote}", json.dumps("GET /test/"))
                expr = re.sub(r"\$\{[^}]+\}", ".*", expr)
                expr = expr.replace("$__rate_interval", "5m").replace("$__range_s", "3600").replace("$__range", "1h")
                rules.append({"record": "server_filter_" + str(len(rules)), "expr": expr})
    assert rules
    fixture = tmp_path / "server_filters.yml"
    fixture.write_text(yaml.safe_dump({"groups": [{"name": "server_filters", "rules": rules}]}))
    result = subprocess.run([promtool(), "check", "rules", str(fixture)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("component", ["receiver", "processor", "exporter"])
def test_collector_component_filter_discovers_selected_collectors(tmp_path, component):
    dashboard = json.loads((DASHBOARDS / "Supporting Dashboards/telemetry_pipeline.json").read_text())
    variable = next(v for v in dashboard["templating"]["list"] if v["name"] == component)
    query = variable["query"]
    if isinstance(query, dict):
        query = query["query"]
    if query.startswith("label_values("):
        selector = query[len("label_values("):].rsplit(",", 1)[0]
        expr = "count by (" + component + ") (" + selector + ")"
    else:
        expr = query[len("query_result("):-1]
    expr = expr.replace("$job", "otel-collector").replace("${instance:regex}", "staging1")
    metric = "otelcol_" + component + "_accepted_spans_total"
    series = [
        {"series": metric + '{source="otelcol-telemetry",job="otelcol-contrib",collector_alias="staging1",' + component + '="otlp"}', "values": "1+0x31"},
        {"series": metric + '{source="otelcol-telemetry",job="otelcol-contrib",collector_alias="other",' + component + '="other"}', "values": "1+0x31"},
    ]
    evaluate(tmp_path, expr, series, [{"labels": '{' + component + '="otlp"}', "value": 1}])
    assert variable["multi"] and variable["includeAll"]
    assert variable["current"]["value"] == ["$__all"]


@pytest.mark.parametrize("values, expected", [
    ("1x31", 1),                   # fresh successful heartbeat
    ("0x31", 0),                   # explicit scrape failure
    ("1x28 _ _", -1),              # no new sample for two minutes
    ("1x28 stale _", -1),          # stale marker must not remove the row
    ("1x10 stale _x18 1", 1),       # recovery
])
def test_collector_outage_keeps_identity_and_reports_missing_telemetry(tmp_path, values, expected):
    evaluate(
        tmp_path,
        expression("Supporting Dashboards/telemetry_pipeline.json", 10, "Status"),
        [{"series": 'up{source="otelcol-telemetry",collector_alias="dev",server_address="127.0.0.1"}',
          "values": values}],
        [{"labels": '{collector_alias="dev",server_address="127.0.0.1"}', "value": expected}],
    )


def test_collector_selector_remembers_missing_instances(tmp_path):
    dashboard = json.loads((DASHBOARDS / "Supporting Dashboards/telemetry_pipeline.json").read_text())
    variable = next(v for v in dashboard["templating"]["list"] if v["name"] == "instance")
    query = variable["query"][len("query_result("):-1]
    evaluate(tmp_path, query,
             [{"series": 'up{source="otelcol-telemetry",collector_alias="gone"}', "values": "1 stale"}],
             [{"labels": '{collector_alias="gone"}', "value": 1}])
    status = panel("Supporting Dashboards/telemetry_pipeline.json", 10)
    override = next(o for o in status["fieldConfig"]["overrides"] if o["matcher"]["options"] == "Status")
    mappings = next(p["value"] for p in override["properties"] if p["id"] == "mappings")
    assert mappings[0]["options"]["-1"]["text"] == "Telemetry missing"


def test_service_overview_defines_daily_median_baselines():
    """Service Overview defines aligned 7-day Daily Median baselines, visible gaps, and deviation stats."""
    overview = json.loads((DASHBOARDS / "Supporting Dashboards/service_overview.json").read_text())
    ov_panels = {p["id"]: p for p in overview["panels"]}
    for pid, ref_id, legend in (
        (10, "C", "Hits Baseline"),
        (7, "B", "Error Rate Baseline"),
        (8, "D", "P95 Latency Baseline"),
    ):
        target = next(t for t in ov_panels[pid]["targets"] if t["refId"] == ref_id)
        expr = target["expr"]
        assert target["legendFormat"] == legend
        assert "quantile(0.5" in expr
        assert "count(" in expr
        assert "count_over_time(" not in expr
        assert "[7d:1d]" not in expr
        assert "unless" in expr
        assert 'span_kind!="SPAN_KIND_PRODUCER"' in expr
        assert 'span_kind!="SPAN_KIND_INTERNAL"' in expr
        assert ">= 5" in expr
        if pid == 10:
            assert expr.count("/ 300") == 1
        if pid == 7:
            assert "100 * quantile(0.5" in expr
            assert "vector(0)" in expr
        if pid == 8:
            assert expr.count("histogram_quantile(") == 14
        for d in range(1, 8):
            assert f"offset {d}d" in expr
        assert expr.count("(") == expr.count(")")
        override = next(
            o for o in ov_panels[pid]["fieldConfig"]["overrides"]
            if o.get("matcher", {}).get("options") == legend
        )
        assert any(
            prop["id"] == "custom.spanNulls" and prop["value"] is False
            for prop in override["properties"]
        )

    # Keep baseline queries consolidated in panels 10, 7, and 8 (no duplicate top Stat scans).
    for removed_id in (301, 302, 303):
        assert removed_id not in ov_panels


def test_service_overview_defines_sql_anomaly_detection():
    """Service Overview panels 10, 7, and 8 display clean percentage/absolute deviation vs 7d baseline."""
    overview = json.loads((DASHBOARDS / "Supporting Dashboards/service_overview.json").read_text())
    ov_panels = {p["id"]: p for p in overview["panels"]}
    specs = (
        (10, "A", "C", "D", "Hits Deviation %", "percent", "100.0 *"),
        (7, "A", "B", "D", "Error Rate Deviation (pp)", "suffix: pp", "a.`__value__` - b.`__value__`"),
        (8, "B", "D", "E", "P95 Latency Deviation %", "percent", "100.0 *"),
    )
    for pid, actual_ref, base_ref, sql_ref, dev_name, unit, expr_part in specs:
        pan = ov_panels[pid]
        assert pan["interval"] == "1m"
        assert pan["maxDataPoints"] >= 2016
        targets = {t["refId"]: t for t in pan["targets"]}
        actual_expr = targets[actual_ref]["expr"]
        assert "[5m]" in actual_expr
        assert "apm_calls_total" not in actual_expr
        assert targets[base_ref]["expr"].endswith("or (vector(0)/vector(0))")
        if pid == 10:
            assert "apm_calls_total" not in targets["B"]["expr"]
        sql_target = targets[sql_ref]
        assert sql_target["datasource"] == {"type": "__expr__", "uid": "__expr__"}
        assert sql_target["type"] == "sql"
        q = sql_target["expression"]
        assert f"FROM {actual_ref} a LEFT JOIN {base_ref} b" in q
        assert "IS NULL" in q
        assert expr_part in q
        assert f"AS `{dev_name}`" in q
        overrides = {o.get("matcher", {}).get("options"): o for o in pan["fieldConfig"]["overrides"]}
        dev_props = {prop["id"]: prop["value"] for prop in overrides[dev_name]["properties"]}
        assert dev_props["unit"] == unit
        assert dev_props["noValue"] == "Unavailable"
        assert dev_props["custom.hideFrom"] == {"legend": False, "tooltip": False, "viz": True}


def test_hits_baseline_five_day_threshold_promtool(tmp_path):
    """At noon (180h), 4 noon windows + 7 midnight windows return empty; 5 noon windows return the median."""
    labels = 'project_name="test",cluster_name="dev",instance="collector",normalized_service="django",span_kind="SPAN_KIND_SERVER",error="false",db_instance=""'
    midnight = {1440 * k: 999 for k in range(7)}

    four_days = dict(midnight)
    for d, v in ((1, 300), (2, 600), (3, 900), (4, 1200)):
        four_days[10800 - 1440 * d] = v
    evaluate_rollups(
        tmp_path,
        _baseline_expr(10, "C"),
        [{"series": f"apm:calls:increase1m{{{labels}}}", "values": _sparse_series(four_days)}],
        [],
    )

    five_days = dict(four_days)
    five_days[10800 - 1440 * 5] = 1500
    evaluate_rollups(
        tmp_path,
        _baseline_expr(10, "C"),
        [{"series": f"apm:calls:increase1m{{{labels}}}", "values": _sparse_series(five_days)}],
        [{"labels": "{}", "value": 3}],
    )


def test_error_rate_baseline_excludes_zero_denominator_windows_promtool(tmp_path):
    """Error Rate baseline excludes zero-denominator windows from its 5-day gate (evaluated at noon)."""
    base = 'project_name="test",cluster_name="dev",instance="collector",normalized_service="django",span_kind="SPAN_KIND_SERVER",db_instance=""'
    midnight = {1440 * k: 100 for k in range(7)}

    # 4 valid noon windows (total > 0) + 1 zero-denominator noon window (total == 0) -> empty
    four_false = dict(midnight)
    four_true = dict(midnight)
    for d, err in ((1, 0), (2, 10), (3, 20), (4, 30)):
        m = 10800 - 1440 * d
        four_false[m] = 100 - err
        if err:
            four_true[m] = err
    four_false[10800 - 1440 * 5] = 0
    evaluate_rollups(
        tmp_path,
        _baseline_expr(7, "B"),
        [
            {"series": f'apm:calls:increase1m{{{base},error="false"}}', "values": _sparse_series(four_false)},
            {"series": f'apm:calls:increase1m{{{base},error="true"}}', "values": _sparse_series(four_true)},
        ],
        [],
    )

    # 5 valid noon windows (total == 100, error rates [0, 10, 20, 30, 40]%) -> median = 20
    valid_false = dict(midnight)
    valid_true = dict(midnight)
    for d, err in ((1, 0), (2, 10), (3, 20), (4, 30), (5, 40)):
        m = 10800 - 1440 * d
        valid_false[m] = 100 - err
        if err:
            valid_true[m] = err
    evaluate_rollups(
        tmp_path,
        _baseline_expr(7, "B"),
        [
            {"series": f'apm:calls:increase1m{{{base},error="false"}}', "values": _sparse_series(valid_false)},
            {"series": f'apm:calls:increase1m{{{base},error="true"}}', "values": _sparse_series(valid_true)},
        ],
        [{"labels": "{}", "value": 20}],
    )


def test_p95_baseline_excludes_missing_histograms_promtool(tmp_path):
    """P95 Latency baseline excludes missing histogram windows from its 5-day gate (evaluated at noon)."""
    base = 'project_name="test",cluster_name="dev",instance="collector",normalized_service="django",span_kind="SPAN_KIND_SERVER",db_instance=""'
    bounds = ("100", "200", "300", "400", "500", "+Inf")
    midnight = {1440 * k: 100 for k in range(7)}

    def bucket_series(day_upper_bounds):
        per_le = {le: dict(midnight) for le in bounds}
        for d, upper in day_upper_bounds:
            m = 10800 - 1440 * d
            for le in bounds:
                per_le[le][m] = 100 if (le == "+Inf" or int(le) >= upper) else 0
        return [
            {
                "series": f'apm:duration_milliseconds_bucket:increase1m{{{base},le="{le}"}}',
                "values": _sparse_series(pts),
            }
            for le, pts in per_le.items()
        ]

    # 4 noon histogram windows + 1 calls-only noon window (no histogram buckets) -> empty
    calls_only = dict(midnight)
    for d in (1, 2, 3, 4, 5):
        calls_only[10800 - 1440 * d] = 100
    evaluate_rollups(
        tmp_path,
        _baseline_expr(8, "D"),
        bucket_series([(1, 100), (2, 200), (3, 300), (4, 400)])
        + [{"series": f'apm:calls:increase1m{{{base},error="false"}}', "values": _sparse_series(calls_only)}],
        [],
    )

    # 5 noon histogram windows -> P95 values [95, 195, 295, 395, 495], median = 295
    evaluate_rollups(
        tmp_path,
        _baseline_expr(8, "D"),
        bucket_series([(1, 100), (2, 200), (3, 300), (4, 400), (5, 500)]),
        [{"labels": "{}", "value": 295}],
    )

