"""Explicit live check: Tempo obeys explicit SDK head-based sampling decisions, not wire flags.

Run against the local development stack: PYTHONPATH=tests/e2e .venv/bin/python tests/e2e/check_sampling.py.
Uses isolated synthetic spans and does not start infrastructure.
"""

import base64
import os
from pathlib import Path
import re
import time
from typing import Optional
import uuid
from urllib.error import HTTPError
from urllib.parse import urlencode

from smoke import eventually, request


def _find_collector_config() -> Optional[Path]:
    for env_var in ("COLLECTOR_DIR", "TP_OTEL_COLLECTOR_DIR"):
        override = os.getenv(env_var)
        if override:
            candidate = Path(override).expanduser() / "base.yaml"
            if candidate.exists():
                return candidate
    compose_file = Path(__file__).resolve().parents[2] / "dev" / "observability-compose.yml"
    if compose_file.exists():
        match = re.search(r"#([0-9a-f]{40}):release\.yaml", compose_file.read_text())
        if match:
            cached = Path.home() / ".cache" / "docker-compose" / match.group(1) / "base.yaml"
            if cached.exists():
                return cached
    return None


def is_spanmetrics_enabled() -> bool:
    try:
        cfg = _find_collector_config()
        if cfg is not None:
            return "spanmetrics" in cfg.read_text()
        return True
    except Exception:
        return True


def _collector_url() -> str:
    host = os.getenv("SMOKE_HOST", "localhost")
    return "http://{}:{}".format(
        os.getenv("SMOKE_COLLECTOR_HOST", host), os.getenv("OTLP_HTTP_PORT", "4318")
    )


def _tempo_url() -> str:
    host = os.getenv("SMOKE_HOST", "localhost")
    return "http://{}:{}".format(os.getenv("SMOKE_TEMPO_HOST", host), os.getenv("TEMPO_PORT", "3200"))


def _prometheus_url() -> str:
    host = os.getenv("SMOKE_HOST", "localhost")
    return "http://{}:{}".format(os.getenv("SMOKE_PROMETHEUS_HOST", host), os.getenv("PROMETHEUS_PORT", "9090"))


def _tempo_stored(tempo: str, trace_id: str) -> bool:
    try:
        return bool(request(tempo + "/api/traces/" + trace_id).get("batches"))
    except HTTPError as exc:
        if exc.code != 404:
            raise
        return False


def _decode_span_id(raw: str) -> str:
    if len(raw) == 16:
        return raw
    try:
        return base64.b64decode(raw).hex()
    except Exception:
        return raw


def _tempo_spans(tempo: str, trace_id: str):
    try:
        batches = request(tempo + "/api/traces/" + trace_id).get("batches", [])
        return [
            (
                _decode_span_id(s["spanId"]),
                _decode_span_id(s["parentSpanId"]) if s.get("parentSpanId") else None,
            )
            for b in batches
            for ss in b.get("scopeSpans", [])
            for s in ss.get("spans", [])
        ]
    except HTTPError as exc:
        if exc.code != 404:
            raise
        return []


def main():
    collector = _collector_url()
    prometheus = _prometheus_url()
    tempo = _tempo_url()
    project = "sampling-probe-" + uuid.uuid4().hex[:12]
    # A missing SDK decision must not retain traces, regardless of wire flags.
    cases = [
        (flags, 1, None, False)
        for flags in (0, 1, 256, 257, 768, 769)
    ]
    # Explicit SDK head-based decisions control retention (including error spans).
    cases.append((0, 1, True, True))   # wire flags 0, attribute sampled True -> kept
    cases.append((1, 1, False, False)) # wire flags 1, attribute sampled False -> dropped
    cases.append((0, 2, False, False)) # error span with sampled False -> dropped
    cases.append((0, 2, True, True))   # error span with sampled True -> kept

    spans = []
    for flags, status, sampled_attr, keep in cases:
        now = time.time_ns()
        span_data = {
            "traceId": uuid.uuid4().hex,
            "spanId": uuid.uuid4().hex[:16],
            "name": "sampling-probe-error" if status == 2 else "sampling-probe",
            "kind": 2,
            "flags": flags,
            "startTimeUnixNano": str(now - 1000000),
            "endTimeUnixNano": str(now),
            "status": {"code": status},
        }
        if sampled_attr is not None:
            span_data["attributes"] = [
                {"key": "tp_trace.sampled", "value": {"boolValue": sampled_attr}}
            ]
        spans.append(span_data)

    total_spans_count = len(spans)

    result = request(
        collector + "/v1/traces",
        {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": project}},
                            {"key": "project_name", "value": {"stringValue": project}},
                        ]
                    },
                    "scopeSpans": [{"scope": {"name": "sampling-probe"}, "spans": spans}],
                }
            ]
        },
    )
    assert not result.get("partialSuccess"), result

    if is_spanmetrics_enabled():
        query = 'sum(apm_calls_total{project_name="' + project + '"})'

        def all_counted():
            rows = request(prometheus + "/api/v1/query?" + urlencode({"query": query}))["data"]["result"]
            return bool(rows) and float(rows[0]["value"][1]) == total_spans_count

        eventually("spanmetrics counted all synthetic spans", all_counted)

    eventually(
        "deterministic sampled spans stored in Tempo",
        lambda: all(_tempo_stored(tempo, span["traceId"]) for span, (_, _, _, keep) in zip(spans, cases) if keep),
    )
    for span, (flags, status, sampled_attr, keep) in zip(spans, cases):
        assert _tempo_stored(tempo, span["traceId"]) == keep, (
            "Unexpected retention: flags={}, status={}, attr={}".format(flags, status, sampled_attr)
        )

    print("PASS unsampled spans absent; head-sampled spans preserved", flush=True)


def check_sdk_export():
    """Verify real SDK requests at 0% sampling increment RED error metrics without reaching Tempo."""
    import tp_trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.trace import SpanKind, Status, StatusCode

    collector = _collector_url()
    tempo = _tempo_url()
    prometheus = _prometheus_url()
    project = "sdk-sampling-probe-" + uuid.uuid4().hex[:12]

    unsampled_traces = []
    error_500_trace = None
    tp_trace._reset_for_testing()
    provider = tp_trace.init(
        project_name=project,
        sample_rate=0.0,
        auto_patch=False,
        metrics_enabled=False,
        exporter=OTLPSpanExporter(endpoint=collector + "/v1/traces"),
        export_batch=True,
    )
    try:
        tracer = provider.get_tracer("sdk-sampling-probe")
        for i in range(22):
            error = i >= 20
            with tracer.start_as_current_span("request", kind=SpanKind.SERVER) as span:
                decision = bool(span.get_span_context().trace_flags.sampled)
                assert not decision, "Expected unsampled decision at sample_rate=0.0"
                tid = format(span.get_span_context().trace_id, "032x")
                unsampled_traces.append(tid)
                if i == 20:
                    error_500_trace = tid
                span.set_attribute("http.response.status_code", 500 if i == 20 else (404 if i == 21 else 200))
                if i == 21:
                    span.set_attribute("error", False)  # Explicit policy overrides error status for metrics.
                span.set_status(Status(StatusCode.ERROR if error else StatusCode.OK))
        assert provider.force_flush()
    finally:
        tp_trace._reset_for_testing()

    # Flush a 100%-sampled sentinel trace so Tempo has ingested past the 0% batch before negative assertions.
    sentinel_project = "sdk-sentinel-probe-" + uuid.uuid4().hex[:12]
    sentinel_provider = tp_trace.init(
        project_name=sentinel_project,
        sample_rate=1.0,
        auto_patch=False,
        metrics_enabled=False,
        exporter=OTLPSpanExporter(endpoint=collector + "/v1/traces"),
        export_batch=True,
    )
    try:
        tracer = sentinel_provider.get_tracer("sdk-sampling-sentinel")
        with tracer.start_as_current_span("sentinel", kind=SpanKind.SERVER) as span:
            assert span.get_span_context().trace_flags.sampled is True
            sentinel_tid = format(span.get_span_context().trace_id, "032x")
        assert sentinel_provider.force_flush()
    finally:
        tp_trace._reset_for_testing()

    if is_spanmetrics_enabled():
        def counted():
            query = 'sum(apm_calls_total{project_name="' + project + '"})'
            rows = request(prometheus + "/api/v1/query?" + urlencode({"query": query}))["data"]["result"]
            return bool(rows) and float(rows[0]["value"][1]) == 22

        eventually("real SDK: all 22 spans counted at sample_rate=0.0", counted)

        def classified_errors():
            query = 'sum by (error, http_status_code) (apm_calls_total{project_name="' + project + '"})'
            rows = request(prometheus + "/api/v1/query?" + urlencode({"query": query}))["data"]["result"]
            return {(r["metric"].get("error"), r["metric"].get("http_status_code")): float(r["value"][1]) for r in rows} == {
                ("false", "200"): 20, ("true", "500"): 1, ("false", "404"): 1,
            }

        eventually("real SDK: RED error/status labels honor explicit false", classified_errors)

    eventually("real SDK: sentinel trace reached Tempo", lambda: _tempo_stored(tempo, sentinel_tid))
    assert error_500_trace is not None
    assert not _tempo_stored(tempo, error_500_trace), "Unsampled HTTP 500 trace unexpectedly in Tempo: " + error_500_trace
    for trace_id in unsampled_traces:
        assert not _tempo_stored(tempo, trace_id), "Unsampled trace unexpectedly in Tempo: " + trace_id
    print("PASS real SDK 0% retention: HTTP 500 counted in metrics and absent from Tempo", flush=True)


def check_whole_trace_head_retention():
    """Verify real SDK head-based sampling retains parent-child hierarchies at 100% and drops at 0%."""
    import tp_trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.trace import SpanKind, Status, StatusCode

    collector = _collector_url()
    tempo = _tempo_url()
    project = "full-tree-head-" + uuid.uuid4().hex[:12]

    # Emit an unsampled parent+error-child trace via the real SDK at 0%.
    tp_trace._reset_for_testing()
    unsampled_provider = tp_trace.init(
        project_name=project,
        sample_rate=0.0,
        auto_patch=False,
        metrics_enabled=False,
        exporter=OTLPSpanExporter(endpoint=collector + "/v1/traces"),
        export_batch=True,
    )
    try:
        tracer = unsampled_provider.get_tracer("full-tree-head-probe")
        with tracer.start_as_current_span("django.request", kind=SpanKind.SERVER) as parent_span:
            parent_ctx = parent_span.get_span_context()
            assert parent_ctx.trace_flags.sampled is False
            parent_span.set_attribute("http.route", "/api/v2.4/dashboard/")
            parent_span.set_status(Status(StatusCode.OK))
            unsampled_tid = format(parent_ctx.trace_id, "032x")
            with tracer.start_as_current_span("redis.execute", kind=SpanKind.CLIENT) as child_span:
                assert child_span.get_span_context().trace_flags.sampled is False
                child_span.set_attribute("db.system", "redis")
                child_span.set_status(Status(StatusCode.ERROR))
        assert unsampled_provider.force_flush()
    finally:
        tp_trace._reset_for_testing()

    # Emit a sampled parent+child trace via the real SDK at 100%.
    sampled_provider = tp_trace.init(
        project_name=project,
        sample_rate=1.0,
        auto_patch=False,
        metrics_enabled=False,
        exporter=OTLPSpanExporter(endpoint=collector + "/v1/traces"),
        export_batch=True,
    )
    try:
        tracer = sampled_provider.get_tracer("full-tree-head-probe")
        with tracer.start_as_current_span("django.request", kind=SpanKind.SERVER) as parent_span:
            parent_ctx = parent_span.get_span_context()
            assert parent_ctx.trace_flags.sampled is True
            parent_span.set_attribute("http.route", "/api/v2.4/dashboard/")
            parent_span.set_status(Status(StatusCode.OK))
            sampled_tid = format(parent_ctx.trace_id, "032x")
            sampled_pid = format(parent_ctx.span_id, "016x")
            with tracer.start_as_current_span("redis.execute", kind=SpanKind.CLIENT) as child_span:
                child_ctx = child_span.get_span_context()
                assert child_ctx.trace_flags.sampled is True
                assert child_ctx.trace_id == parent_ctx.trace_id
                child_span.set_attribute("db.system", "redis")
                child_span.set_status(Status(StatusCode.OK))
                sampled_cid = format(child_ctx.span_id, "016x")
        assert sampled_provider.force_flush()
    finally:
        tp_trace._reset_for_testing()

    def both_spans_with_hierarchy():
        spans = _tempo_spans(tempo, sampled_tid)
        return {(sampled_pid, None), (sampled_cid, sampled_pid)}.issubset(set(spans)) and {
            sid for sid, _ in spans
        } == {sampled_pid, sampled_cid}

    eventually(
        "full parent-child head-sampled trace stored in Tempo",
        both_spans_with_hierarchy,
    )
    assert not _tempo_spans(tempo, unsampled_tid), "Unsampled trace unexpectedly in Tempo: " + unsampled_tid
    print("PASS full parent-child hierarchy retained for real SDK 100% trace", flush=True)


if __name__ == "__main__":
    main()
    check_sdk_export()
    check_whole_trace_head_retention()
