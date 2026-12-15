from unittest.mock import MagicMock

import pytest
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tp_trace.exporter import SafeSpanExporter
from tp_trace.normalize import resolve_span_service_name


def _make_span_mock(attrs):
    span = MagicMock()
    span.attributes = attrs
    return span


class _SpanWithoutAttrs:
    pass


@pytest.mark.parametrize(
    ("span", "base_service_name", "expected"),
    [
        # Guard clauses: empty / None base_service_name
        (_make_span_mock({"normalized.service": "django"}), "", ""),
        (_make_span_mock({"normalized.service": "django"}), None, None),
        # Missing attributes or missing normalized.service
        (_SpanWithoutAttrs(), "testpress", "testpress"),
        (_make_span_mock(None), "testpress", "testpress"),
        (_make_span_mock({}), "testpress", "testpress"),
        (_make_span_mock({"normalized.service": None}), "testpress", "testpress"),
        (_make_span_mock({"normalized.service": "   "}), "testpress", "testpress"),
        # Unknown service falls back to base_service_name
        (_make_span_mock({"normalized.service": "custom-worker"}), "testpress", "testpress"),
        # Static categories + whitespace/case insensitivity
        (_make_span_mock({"normalized.service": "django"}), "testpress", "testpress-django"),
        (_make_span_mock({"normalized.service": "  DJANGO  "}), "testpress", "testpress-django"),
        (_make_span_mock({"normalized.service": "pgbouncer"}), "testpress", "testpress-pgbouncer"),
        (_make_span_mock({"normalized.service": "redis"}), "testpress", "testpress-redis"),
        (_make_span_mock({"normalized.service": "REDIS"}), "testpress", "testpress-redis"),
        (_make_span_mock({"normalized.service": "celery"}), "testpress", "testpress-celery"),
        (_make_span_mock({"normalized.service": "requests"}), "testpress", "testpress-http"),
        (_make_span_mock({"normalized.service": " Requests "}), "testpress", "testpress-http"),
        # PostgreSQL primary vs replica + aliases + db.role edge cases
        (_make_span_mock({"normalized.service": "postgres"}), "testpress", "testpress-postgres-primary"),
        (_make_span_mock({"normalized.service": "postgres", "db.role": "primary"}), "testpress", "testpress-postgres-primary"),
        (_make_span_mock({"normalized.service": "postgres", "db.role": "writer"}), "testpress", "testpress-postgres-primary"),
        (_make_span_mock({"normalized.service": "postgres", "db.role": None}), "testpress", "testpress-postgres-primary"),
        (_make_span_mock({"normalized.service": "postgres", "db.role": "replica"}), "testpress", "testpress-postgres-replica"),
        (_make_span_mock({"normalized.service": "POSTGRESQL", "db.role": "  REPLICA "}), "testpress", "testpress-postgres-replica"),
        (_make_span_mock({"normalized.service": "postgresql", "db.role": "primary"}), "testpress", "testpress-postgres-primary"),
        # AWS / boto matching
        (_make_span_mock({"normalized.service": "boto"}), "testpress", "testpress-aws"),
        (_make_span_mock({"normalized.service": " BOTO "}), "testpress", "testpress-aws"),
        (_make_span_mock({"normalized.service": "aws"}), "testpress", "testpress-aws"),
        (_make_span_mock({"normalized.service": "aws-s3"}), "testpress", "testpress-aws"),
        (_make_span_mock({"normalized.service": "  AWS-SQS  "}), "testpress", "testpress-aws"),
    ],
)
def test_resolve_span_service_name_categories(span, base_service_name, expected):
    assert resolve_span_service_name(span, base_service_name) == expected


def test_safe_exporter_sets_distinct_service_names_in_single_trace():
    memory_exporter = InMemorySpanExporter()
    safe_exporter = SafeSpanExporter(memory_exporter)
    resource = Resource.create({"service.name": "testpress", "project_name": "testpress"})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(SimpleSpanProcessor(safe_exporter))
    tracer = provider.get_tracer("test")

    with tracer.start_as_current_span("GET /api/v3/attempts/", attributes={"normalized.service": "django"}):
        with tracer.start_as_current_span(
            "SELECT primary", attributes={"normalized.service": "postgres", "db.role": "primary"}
        ):
            pass
        with tracer.start_as_current_span(
            "SELECT replica", attributes={"normalized.service": "postgres", "db.role": "replica"}
        ):
            pass
        with tracer.start_as_current_span("REDIS GET", attributes={"normalized.service": "redis"}):
            pass

    spans = memory_exporter.get_finished_spans()
    assert len(spans) == 4
    service_names = {s.name: s.resource.attributes["service.name"] for s in spans}
    assert service_names == {
        "GET /api/v3/attempts/": "testpress-django",
        "SELECT primary": "testpress-postgres-primary",
        "SELECT replica": "testpress-postgres-replica",
        "REDIS GET": "testpress-redis",
    }
    for s in spans:
        assert s.resource.attributes["project_name"] == "testpress"
