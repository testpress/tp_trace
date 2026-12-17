"""Tests for exact per-request time breakdown tracking."""

from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import SpanKind

from tp_trace.breakdown import RequestBreakdownSpanProcessor, compute_request_breakdown
from tp_trace.config import SDKConfig
from tp_trace.metrics import create_red_metrics_recorder, set_metrics_recorder


def _ms(val: float) -> int:
    return int(val * 1_000_000)


def test_compute_request_breakdown_no_dependencies():
    res = compute_request_breakdown(_ms(0), _ms(100), [])
    assert res == {("django", "", ""): 100.0}


def test_compute_request_breakdown_sequential_dependencies():
    intervals = [
        (_ms(10), _ms(50), "postgres", "default", "default"),
        (_ms(60), _ms(75), "redis", "", ""),
    ]
    res = compute_request_breakdown(_ms(0), _ms(100), intervals)
    assert res[("postgres", "default", "default")] == 40.0
    assert res[("redis", "", "")] == 15.0
    assert res[("django", "", "")] == 45.0
    assert sum(res.values()) == 100.0


def test_compute_request_breakdown_overlapping_parallel_dependencies():
    # Two parallel 48ms DB calls during a 60ms request:
    # Overlap [0, 48] is split equally (24ms each), remaining 12ms is Django.
    intervals = [
        (_ms(0), _ms(48), "postgres", "default", ""),
        (_ms(0), _ms(48), "postgres", "slave1", ""),
    ]
    res = compute_request_breakdown(_ms(0), _ms(60), intervals)
    assert res[("postgres", "default", "")] == 24.0
    assert res[("postgres", "slave1", "")] == 24.0
    assert res[("django", "", "")] == 12.0
    assert sum(res.values()) == 60.0


def test_compute_request_breakdown_partial_overlap_and_clamping():
    # Request [10, 110] (100ms)
    # Child A: [0, 50] -> clamped [10, 50]
    # Child B: [30, 80] -> overlap [30, 50] split 10ms each; [50, 80] is 30ms to B
    # Total dep = 70ms ([10, 80]), Django = 30ms ([80, 110])
    intervals = [
        (_ms(0), _ms(50), "postgres", "default", ""),
        (_ms(30), _ms(80), "requests", "", ""),
    ]
    res = compute_request_breakdown(_ms(10), _ms(110), intervals)
    assert res[("postgres", "default", "")] == 30.0  # 20ms solo + 10ms shared
    assert res[("requests", "", "")] == 40.0  # 10ms shared + 30ms solo
    assert res[("django", "", "")] == 30.0
    assert sum(res.values()) == 100.0


def test_span_processor_records_django_http_and_excludes_non_http_and_pgbouncer():
    reader = InMemoryMetricReader()
    cfg = SDKConfig(project_name="proj-a", cluster_name="dev")
    recorder = create_red_metrics_recorder(config=cfg, metric_readers=[reader])
    set_metrics_recorder(recorder)

    provider = TracerProvider()
    proc = RequestBreakdownSpanProcessor(max_active_requests=100)
    provider.add_span_processor(proc)
    tracer = provider.get_tracer("test")

    try:
        # 1. Valid Django HTTP SERVER request with postgres, redis, and pgbouncer (excluded)
        with tracer.start_as_current_span(
            "GET /items/",
            kind=SpanKind.SERVER,
            attributes={
                "normalized.service": "django",
                "normalized.operation": "GET /items/",
                "project_name": "proj-a",
                "cluster_name": "dev",
            },
        ):
            with tracer.start_as_current_span(
                "SELECT",
                kind=SpanKind.CLIENT,
                attributes={
                    "normalized.service": "postgres",
                    "db.instance": "default",
                    "db.connection.pool": "pool1",
                },
            ):
                pass
            with tracer.start_as_current_span(
                "GET",
                kind=SpanKind.CLIENT,
                attributes={"normalized.service": "redis"},
            ):
                pass
            with tracer.start_as_current_span(
                "connect",
                kind=SpanKind.CLIENT,
                attributes={"normalized.service": "pgbouncer", "db.instance": "default"},
            ):
                pass

        # 2. django.command.* SERVER span should NOT be recorded
        with tracer.start_as_current_span(
            "django.command.migrate",
            kind=SpanKind.SERVER,
            attributes={
                "normalized.service": "django",
                "normalized.operation": "django.command.migrate",
            },
        ):
            with tracer.start_as_current_span(
                "SELECT",
                kind=SpanKind.CLIENT,
                attributes={"normalized.service": "postgres", "db.instance": "default"},
            ):
                pass

        # 3. Celery CONSUMER trace should NOT be recorded
        with tracer.start_as_current_span(
            "celery.run",
            kind=SpanKind.CONSUMER,
            attributes={"normalized.service": "celery", "normalized.operation": "celery.run"},
        ):
            with tracer.start_as_current_span(
                "SELECT",
                kind=SpanKind.CLIENT,
                attributes={"normalized.service": "postgres", "db.instance": "default"},
            ):
                pass

        metrics_data = reader.get_metrics_data()
        breakdown_points = []
        for rm in metrics_data.resource_metrics:
            for sm in rm.scope_metrics:
                for metric in sm.metrics:
                    if metric.name == "apm_request_time_breakdown_milliseconds_total":
                        breakdown_points.extend(metric.data.data_points)

        by_dep = {dp.attributes["dependency"]: dp.value for dp in breakdown_points}
        assert "django" in by_dep
        assert "postgres / default" in by_dep
        assert "redis" in by_dep
        assert "pgbouncer / default" not in by_dep
        assert all(dp.attributes["project_name"] == "proj-a" for dp in breakdown_points)
        assert all(dp.attributes["metric_source"] == "tp_trace_sdk" for dp in breakdown_points)
        assert all(dp.attributes["worker_id"] for dp in breakdown_points)
    finally:
        provider.shutdown()
        recorder.shutdown()
        set_metrics_recorder(None)


def test_span_processor_evicts_oldest_when_capped():
    proc = RequestBreakdownSpanProcessor(max_active_requests=2)
    provider = TracerProvider()
    provider.add_span_processor(proc)
    tracer = provider.get_tracer("test")

    s1 = tracer.start_span("r1", kind=SpanKind.SERVER)
    s2 = tracer.start_span("r2", kind=SpanKind.SERVER)
    s3 = tracer.start_span("r3", kind=SpanKind.SERVER)
    try:
        assert len(proc._server_buckets) == 2
        assert s1.get_span_context().span_id not in proc._server_buckets
        assert s2.get_span_context().span_id in proc._server_buckets
        assert s3.get_span_context().span_id in proc._server_buckets
    finally:
        s1.end()
        s2.end()
        s3.end()
        provider.shutdown()


def test_compute_request_breakdown_large_n_plus_one_is_fast():
    import time

    intervals = [(i * 100_000, i * 100_000 + 50_000, "postgres", "default", "") for i in range(5000)]
    t0 = time.monotonic()
    res = compute_request_breakdown(_ms(0), _ms(600), intervals)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.25
    assert abs(res[("postgres", "default", "")] - 250.0) < 1e-6
    assert abs(res[("django", "", "")] - 350.0) < 1e-6


def test_span_processor_caps_intervals_per_request():
    proc = RequestBreakdownSpanProcessor(max_intervals_per_request=3)
    provider = TracerProvider()
    provider.add_span_processor(proc)
    tracer = provider.get_tracer("test")

    try:
        with tracer.start_as_current_span("outer", kind=SpanKind.SERVER) as srv:
            sid = srv.get_span_context().span_id
            with tracer.start_as_current_span("internal_step", kind=SpanKind.INTERNAL):
                for _ in range(5):
                    with tracer.start_as_current_span(
                        "q",
                        kind=SpanKind.CLIENT,
                        attributes={"normalized.service": "postgres", "db.instance": "default"},
                    ):
                        pass
            assert len(proc._server_buckets[sid].intervals) == 3
            assert proc._server_buckets[sid].dropped_intervals == 2
        assert proc._span_parents == {}
    finally:
        provider.shutdown()


def test_span_processor_isolates_nested_server_spans_sharing_trace_id():
    reader = InMemoryMetricReader()
    cfg = SDKConfig(project_name="proj-nested", cluster_name="dev")
    recorder = create_red_metrics_recorder(config=cfg, metric_readers=[reader])
    set_metrics_recorder(recorder)

    provider = TracerProvider()
    proc = RequestBreakdownSpanProcessor()
    provider.add_span_processor(proc)
    tracer = provider.get_tracer("test")

    try:
        with tracer.start_as_current_span(
            "GET /outer/",
            kind=SpanKind.SERVER,
            attributes={"normalized.service": "django", "normalized.operation": "GET /outer/"},
        ):
            with tracer.start_as_current_span(
                "redis_call",
                kind=SpanKind.CLIENT,
                attributes={"normalized.service": "redis"},
            ):
                pass
            # Inner SERVER span in the same trace (e.g. in-process test client or self-call)
            with tracer.start_as_current_span(
                "GET /inner/",
                kind=SpanKind.SERVER,
                attributes={"normalized.service": "django", "normalized.operation": "GET /inner/"},
            ):
                with tracer.start_as_current_span(
                    "inner_pg",
                    kind=SpanKind.CLIENT,
                    attributes={"normalized.service": "postgres", "db.instance": "default"},
                ):
                    pass

        metrics_data = reader.get_metrics_data()
        breakdown_points = []
        for rm in metrics_data.resource_metrics:
            for sm in rm.scope_metrics:
                for metric in sm.metrics:
                    if metric.name == "apm_request_time_breakdown_milliseconds_total":
                        breakdown_points.extend(metric.data.data_points)

        deps = {dp.attributes["dependency"] for dp in breakdown_points}
        assert deps == {"django", "redis", "postgres / default"}
    finally:
        provider.shutdown()
        recorder.shutdown()
        set_metrics_recorder(None)


def test_record_request_time_breakdown_enforces_cardinality_limit():
    from tp_trace.config import SDKConfig
    from tp_trace.metrics import create_red_metrics_recorder

    reader = InMemoryMetricReader()
    cfg = SDKConfig(project_name="proj", cluster_name="dev", metric_cardinality_limit=2)
    recorder = create_red_metrics_recorder(config=cfg, metric_readers=[reader])
    try:
        recorder.record_request_time_breakdown(
            breakdown={
                ("django", "", ""): 10.0,
                ("postgres", "default", ""): 20.0,
                ("custom-peer-1.example.com", "", ""): 5.0,
                ("custom-peer-2.example.com", "", ""): 7.0,
            }
        )
        metrics_data = reader.get_metrics_data()
        breakdown_points = []
        for rm in metrics_data.resource_metrics:
            for sm in rm.scope_metrics:
                for metric in sm.metrics:
                    if metric.name == "apm_request_time_breakdown_milliseconds_total":
                        breakdown_points.extend(metric.data.data_points)

        deps = {dp.attributes["dependency"] for dp in breakdown_points}
        assert deps == {"django", "postgres / default", "__other__"}
        overflow_dp = next(dp for dp in breakdown_points if dp.attributes["dependency"] == "__other__")
        assert abs(overflow_dp.value - 12.0) < 1e-6

        grouping_points = [
            dp
            for rm in metrics_data.resource_metrics
            for sm in rm.scope_metrics
            for m in sm.metrics
            if m.name == "apm_cardinality_grouping_total"
            for dp in m.data.data_points
        ]
        assert grouping_points
        assert all(dp.attributes.get("scope") == "request_breakdown" for dp in grouping_points)
        assert all(dp.attributes.get("cause") == "request_breakdown_series_limit" for dp in grouping_points)

        # Even when the limit is already saturated, core "django" for a new project/cluster is never collapsed into __other__.
        recorder.record_request_time_breakdown(
            breakdown={("django", "", ""): 15.0},
            project_name="other-proj",
            cluster_name="prod",
        )
        metrics_data = reader.get_metrics_data()
        other_proj_django = [
            dp for rm in metrics_data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics
            if m.name == "apm_request_time_breakdown_milliseconds_total"
            for dp in m.data.data_points
            if dp.attributes.get("project_name") == "other-proj" and dp.attributes.get("normalized_service") == "django"
        ]
        assert len(other_proj_django) == 1
        assert abs(other_proj_django[0].value - 15.0) < 1e-6
    finally:
        recorder.shutdown()


def test_request_breakdown_emits_dropped_metrics_for_caps():
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from tp_trace.config import SDKConfig
    from tp_trace.metrics import create_red_metrics_recorder, set_metrics_recorder

    reader = InMemoryMetricReader()
    cfg = SDKConfig(project_name="proj", cluster_name="dev")
    recorder = create_red_metrics_recorder(config=cfg, metric_readers=[reader])
    set_metrics_recorder(recorder)

    processor = RequestBreakdownSpanProcessor(
        max_active_requests=1,
        max_intervals_per_request=2,
        max_span_parents=2,
    )
    provider = TracerProvider()
    provider.add_span_processor(processor)
    tracer = provider.get_tracer("test")

    try:
        with tracer.start_as_current_span(
            "GET /api/heavy",
            kind=trace.SpanKind.SERVER,
            attributes={"normalized.service": "django", "normalized.operation": "django.view.heavy"},
        ):
            for idx in range(4):
                with tracer.start_as_current_span(
                    f"db-{idx}",
                    kind=trace.SpanKind.CLIENT,
                    attributes={"normalized.service": "postgres", "db.instance": "default"},
                ):
                    pass

            # Concurrent nested spans saturate max_span_parents=2 and trigger eviction.
            with tracer.start_as_current_span("nested-1"):
                with tracer.start_as_current_span("nested-2"):
                    with tracer.start_as_current_span("nested-3"):
                        pass

        # Two concurrent SERVER spans saturate max_active_requests=1 and evict the first bucket.
        with tracer.start_as_current_span(
            "GET /api/outer",
            kind=trace.SpanKind.SERVER,
            attributes={"normalized.service": "django", "normalized.operation": "django.view.outer"},
        ):
            with tracer.start_as_current_span(
                "GET /api/concurrent",
                kind=trace.SpanKind.SERVER,
                attributes={"normalized.service": "django", "normalized.operation": "django.view.concurrent"},
            ):
                pass

        metrics_data = reader.get_metrics_data()
        dropped_by_reason = {}
        seen_services = set()
        for rm in metrics_data.resource_metrics:
            for sm in rm.scope_metrics:
                for metric in sm.metrics:
                    if metric.name == "apm_request_time_breakdown_dropped_total":
                        for dp in metric.data.data_points:
                            reason = dp.attributes.get("reason")
                            seen_services.add(dp.attributes.get("normalized_service"))
                            dropped_by_reason[reason] = dropped_by_reason.get(reason, 0) + dp.value

        assert seen_services == {"django"}
        assert dropped_by_reason.get("interval_cap") == 2
        assert dropped_by_reason.get("parent_map_eviction") == 1
        assert dropped_by_reason.get("server_bucket_eviction") == 1
    finally:
        provider.shutdown()
        recorder.shutdown()
        set_metrics_recorder(None)


def test_breakdown_classifies_dependencies_without_request_thread_normalization():
    """RequestBreakdownSpanProcessor classifies raw CLIENT spans when RouteEnrichingSpanProcessor skips on_end."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.trace import SpanKind
    from tp_trace.route_context import RouteEnrichingSpanProcessor

    reader = InMemoryMetricReader()
    cfg = SDKConfig(project_name="raw-deps", cluster_name="dev")
    recorder = create_red_metrics_recorder(config=cfg, metric_readers=[reader])
    set_metrics_recorder(recorder)

    provider = TracerProvider()
    provider.add_span_processor(RouteEnrichingSpanProcessor(static_attributes={"project_name": "raw-deps", "cluster_name": "dev"}))
    provider.add_span_processor(RequestBreakdownSpanProcessor())
    tracer = provider.get_tracer("test.raw_deps")

    try:
        with tracer.start_as_current_span(
            "GET /items/",
            kind=SpanKind.SERVER,
            attributes={"normalized.service": "django", "normalized.operation": "GET /items/"},
        ):
            with tracer.start_as_current_span("pg", kind=SpanKind.CLIENT, attributes={"db.system": "postgresql", "db.instance": "default"}):
                pass
            with tracer.start_as_current_span("pg2", kind=SpanKind.CLIENT, attributes={"db.system.name": "postgresql", "db.instance": "read1"}):
                pass
            with tracer.start_as_current_span("redis", kind=SpanKind.CLIENT, attributes={"db.system": "redis"}):
                pass
            with tracer.start_as_current_span("s3", kind=SpanKind.CLIENT, attributes={"rpc.system": "aws-api"}):
                pass
            with tracer.start_as_current_span("http", kind=SpanKind.CLIENT, attributes={"peer.service": "api.example.com"}):
                pass

        metrics_data = reader.get_metrics_data()
        deps = {
            dp.attributes["dependency"]
            for rm in metrics_data.resource_metrics
            for sm in rm.scope_metrics
            for m in sm.metrics
            if m.name == "apm_request_time_breakdown_milliseconds_total"
            for dp in m.data.data_points
        }
        assert deps == {"django", "postgres / default", "postgres / read1", "redis", "aws-s3", "api.example.com"}
    finally:
        provider.shutdown()
        recorder.shutdown()
        set_metrics_recorder(None)


def test_spans_omit_project_and_cluster_attrs_and_breakdown_reads_resource():
    """Verify project_name/cluster_name are kept on Resource only and breakdown preserves labels & precedence."""
    import tp_trace
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    tp_trace._reset_for_testing()
    exporter = InMemorySpanExporter()
    metric_reader = InMemoryMetricReader()
    cfg = SDKConfig(project_name="cfg-proj", cluster_name="cfg-cluster")
    recorder = create_red_metrics_recorder(config=cfg, metric_readers=[metric_reader])
    set_metrics_recorder(recorder)

    provider = tp_trace.init(
        project_name="cfg-proj",
        cluster_name="cfg-cluster",
        exporter=exporter,
        export_batch=False,
        auto_patch=False,
        metrics_enabled=False,
    )
    # Attach test recorder so breakdown processor records into our InMemoryMetricReader
    set_metrics_recorder(recorder)

    try:
        tracer = provider.get_tracer("test.resource.labels")
        with tracer.start_as_current_span(
            "GET /items/",
            kind=SpanKind.SERVER,
            attributes={"normalized.service": "django", "normalized.operation": "GET /items/"},
        ):
            with tracer.start_as_current_span(
                "SELECT",
                kind=SpanKind.CLIENT,
                attributes={"db.system": "postgresql", "db.instance": "default"},
            ):
                pass

        finished = exporter.get_finished_spans()
        assert len(finished) == 2
        for sp in finished:
            assert "project_name" not in sp.attributes
            assert "cluster_name" not in sp.attributes
            assert sp.resource.attributes["project_name"] == "cfg-proj"
            assert sp.resource.attributes["cluster_name"] == "cfg-cluster"

        metrics_data = metric_reader.get_metrics_data()
        breakdown_points = [
            dp
            for rm in metrics_data.resource_metrics
            for sm in rm.scope_metrics
            for m in sm.metrics
            if m.name == "apm_request_time_breakdown_milliseconds_total"
            for dp in m.data.data_points
        ]
        assert breakdown_points
        assert all(dp.attributes["project_name"] == "cfg-proj" for dp in breakdown_points)
        assert all(dp.attributes["cluster_name"] == "cfg-cluster" for dp in breakdown_points)
    finally:
        provider.shutdown()
        recorder.shutdown()
        set_metrics_recorder(None)
        tp_trace._reset_for_testing()

    # Precedence: span attrs (if explicitly provided) > span.resource.attributes > SDKConfig fallback
    reader2 = InMemoryMetricReader()
    cfg2 = SDKConfig(project_name="fallback-proj", cluster_name="fallback-cluster")
    rec2 = create_red_metrics_recorder(config=cfg2, metric_readers=[reader2])
    set_metrics_recorder(rec2)
    proc2 = RequestBreakdownSpanProcessor(max_intervals_per_request=1)
    p_res = TracerProvider(resource=Resource.create({"project_name": "res-proj", "cluster_name": "res-cluster"}))
    p_res.add_span_processor(proc2)
    t_res = p_res.get_tracer("test.res")

    try:
        with t_res.start_as_current_span(
            "GET /res/",
            kind=SpanKind.SERVER,
            attributes={"normalized.service": "django", "normalized.operation": "GET /res/"},
        ):
            with t_res.start_as_current_span("q1", kind=SpanKind.CLIENT, attributes={"db.system": "redis"}):
                pass
            with t_res.start_as_current_span("q2", kind=SpanKind.CLIENT, attributes={"db.system": "redis"}):
                pass

        with t_res.start_as_current_span(
            "GET /span-override/",
            kind=SpanKind.SERVER,
            attributes={
                "normalized.service": "django",
                "normalized.operation": "GET /span-override/",
                "project_name": "span-proj",
                "cluster_name": "span-cluster",
            },
        ):
            pass

        md2 = reader2.get_metrics_data()
        bd_pairs = {
            (dp.attributes["project_name"], dp.attributes["cluster_name"])
            for rm in md2.resource_metrics
            for sm in rm.scope_metrics
            for m in sm.metrics
            if m.name == "apm_request_time_breakdown_milliseconds_total"
            for dp in m.data.data_points
        }
        assert ("res-proj", "res-cluster") in bd_pairs
        assert ("span-proj", "span-cluster") in bd_pairs

        dropped_pairs = {
            (dp.attributes["project_name"], dp.attributes["cluster_name"])
            for rm in md2.resource_metrics
            for sm in rm.scope_metrics
            for m in sm.metrics
            if m.name == "apm_request_time_breakdown_dropped_total"
            for dp in m.data.data_points
        }
        assert dropped_pairs == {("res-proj", "res-cluster")}
    finally:
        p_res.shutdown()
        rec2.shutdown()
        set_metrics_recorder(None)
