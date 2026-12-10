from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.sampling import ALWAYS_ON, Decision, Sampler, SamplingResult
from opentelemetry.trace import SpanKind

from tp_trace import metrics, tracing
from tp_trace.breakdown import RequestBreakdownSpanProcessor
from tp_trace.integrations.django.middleware import _make_hook_wrapper, _make_traced_middleware_factory
from tp_trace.integrations.django.template import traced_template_render, traced_template_response_render
from tp_trace.integrations.django.view import _RESPONSE_PARENT_SPANS


class RecordOnlySampler(Sampler):
    def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None):
        return SamplingResult(Decision.RECORD_ONLY, attributes, trace_state)

    def get_description(self):
        return "record only"


class SpanCapture(SpanProcessor):
    def __init__(self):
        self.spans = []

    def on_end(self, span):
        self.spans.append(span)


@pytest.mark.parametrize("sampled", [False, True])
def test_django_internal_spans_and_request_breakdown(monkeypatch, sampled):
    provider = TracerProvider(sampler=ALWAYS_ON if sampled else RecordOnlySampler())
    captured = SpanCapture()
    provider.add_span_processor(captured)
    provider.add_span_processor(RequestBreakdownSpanProcessor())
    tracer = provider.get_tracer("test")
    monkeypatch.setattr(tracing, "get_tracer", lambda name: tracer)
    breakdowns = []
    monkeypatch.setattr(metrics, "record_request_time_breakdown", lambda **kw: breakdowns.append(kw["breakdown"]))

    class Response:
        template_name = "page.html"

    response = Response()
    template = SimpleNamespace(name="page.html")
    request = SimpleNamespace(path="/page/")

    def query():
        with tracer.start_as_current_span(
            "SELECT", kind=SpanKind.CLIENT, attributes={"normalized.service": "postgres"}
        ):
            return "rendered"

    def render(_request):
        return traced_template_response_render(
            lambda: traced_template_render(query, template, (), {}), response, (), {}
        )

    middleware = _make_traced_middleware_factory(None, "example.middleware", lambda get_response: get_response)(render)
    hook = _make_hook_wrapper(None, "example.Middleware", "Middleware", "process_request")
    with tracer.start_as_current_span(
        "GET /page/", kind=SpanKind.SERVER, attributes={"normalized.service": "django"}
    ) as root:
        _RESPONSE_PARENT_SPANS[response] = root
        assert hook(middleware, None, (request,), {}) == "rendered"

    assert response not in _RESPONSE_PARENT_SPANS
    spans = {span.name: span for span in captured.spans}
    internal = {span.name for span in spans.values() if span.kind == SpanKind.INTERNAL}
    assert internal == (
        {
            "example.Middleware.process_request",
            "example.middleware.__call__",
            "django.template.response.TemplateResponse.render",
            "django.template: page.html",
        }
        if sampled
        else set()
    )
    parent = spans["django.template: page.html"] if sampled else spans["GET /page/"]
    assert spans["SELECT"].parent == parent.context
    assert len(breakdowns) == 1
    assert breakdowns[0][("postgres", "", "")] > 0
    assert breakdowns[0][("django", "", "")] > 0
    provider.shutdown()
