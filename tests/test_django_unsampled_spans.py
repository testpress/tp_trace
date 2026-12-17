from types import SimpleNamespace

import django
from django.conf import settings
from django.http import HttpResponse
from django.template import engines
from django.template.response import TemplateResponse
from django.test import RequestFactory
from django.urls import clear_url_caches, path
from django.utils.deprecation import MiddlewareMixin
from django.views.generic.base import View
import pytest
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF, ALWAYS_ON, Decision, Sampler, SamplingResult
from opentelemetry.trace import SpanKind

import tp_trace
from tp_trace import metrics, tracing
from tp_trace.breakdown import RequestBreakdownSpanProcessor
from tp_trace.integrations import get_integration_manager
from tp_trace.integrations.django.middleware import _make_hook_wrapper, _make_traced_middleware_factory
from tp_trace.integrations.django.template import traced_template_render, traced_template_response_render
from tp_trace.integrations.django.view import (
    _RESPONSE_PARENT_SPANS,
    _in_view_dispatch,
    traced_get_response,
    traced_view_dispatch,
    traced_view_setup,
)
import tp_trace.integrations.django.view as django_view_mod
from tp_trace.metrics import create_red_metrics_recorder, set_metrics_recorder
from tp_trace.route_context import (
    RouteEnrichingSpanProcessor,
    get_current_method,
    get_current_route,
    get_current_tags,
    get_current_view,
    reset_request_tags,
    set_request_tag,
)


if not settings.configured:
    settings.configure(
        DEBUG=False,
        SECRET_KEY="test-secret-key-12345",
        ROOT_URLCONF=__name__,
        ALLOWED_HOSTS=["*"],
        MIDDLEWARE=[
            "django.middleware.security.SecurityMiddleware",
            "django.middleware.common.CommonMiddleware",
        ],
        TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates", "DIRS": [], "APP_DIRS": False}],
    )
    django.setup()


class RecordOnlySampler(Sampler):
    def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None):
        return SamplingResult(Decision.RECORD_ONLY, attributes, trace_state)

    def get_description(self):
        return "record only"


class SpanCapture(SpanProcessor):
    def __init__(self):
        self.started = []
        self.spans = []

    def on_start(self, span, parent_context=None):
        self.started.append((span.name, span.kind, span.parent.span_id if span.parent else None))

    def on_end(self, span):
        self.spans.append(span)


class _ManualClock:
    def __init__(self, start_ns=1_000_000_000):
        self.now_ns = start_ns

    def __call__(self):
        return self.now_ns

    def advance_ms(self, ms):
        self.now_ns += int(ms * 1_000_000)


class TenantMiddleware(MiddlewareMixin):
    def process_request(self, request):
        request.institute = SimpleNamespace(subdomain="acme")


class BaseAPIView(View):
    """Minimal DRF-style APIView stub to exercise APIView.dispatch + View.dispatch."""

    def dispatch(self, request, *args, **kwargs):
        return super().dispatch(request, *args, **kwargs)


class SampleCBV(View):
    def get(self, request, item_id=None):
        tracer = otel_trace.get_tracer("test.dep")
        with tracer.start_as_current_span(
            "SELECT",
            kind=SpanKind.CLIENT,
            attributes={"normalized.service": "postgres", "db.system": "postgresql", "db.instance": "default"},
        ):
            pass
        with tracer.start_as_current_span(
            "GET",
            kind=SpanKind.CLIENT,
            attributes={"normalized.service": "redis", "db.system": "redis"},
        ):
            pass
        return HttpResponse(f"ok-{item_id}", status=200)


class SampleViewSet(BaseAPIView):
    @classmethod
    def as_view(cls, actions=None, **initkwargs):
        actions = actions or {}

        def view(request, *args, **kwargs):
            self = cls(**initkwargs)
            self.setup(request, *args, **kwargs)
            action = actions.get(request.method.lower(), "list")
            self.action = action
            for method, act in actions.items():
                setattr(self, method, getattr(self, act))
            return self.dispatch(request, *args, **kwargs)

        view.cls = cls
        view.actions = actions
        return view

    def list(self, request):
        tracer = otel_trace.get_tracer("test.dep")
        with tracer.start_as_current_span(
            "SELECT",
            kind=SpanKind.CLIENT,
            attributes={"normalized.service": "postgres", "db.system": "postgresql", "db.instance": "default"},
        ):
            pass
        return HttpResponse("list-ok", status=200)


class DeferredTemplateView(View):
    def get(self, request):
        tpl = engines["django"].from_string("<h1>{{ name }}</h1>")
        tpl.template.name = "page.html"
        return TemplateResponse(request, tpl, {"name": "World"})


urlpatterns = [
    path("items/<int:item_id>/", SampleCBV.as_view(), name="item-detail"),
    path("api/orders/", SampleViewSet.as_view(actions={"get": "list"}), name="orders-list"),
    path("deferred-template/", DeferredTemplateView.as_view(), name="deferred-template"),
]


@pytest.fixture
def django_integration_env():
    tp_trace._reset_for_testing()
    orig_urlconf = settings.ROOT_URLCONF
    orig_mw = list(settings.MIDDLEWARE)
    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = [
        "django.middleware.security.SecurityMiddleware",
        f"{__name__}.TenantMiddleware",
    ]
    clear_url_caches()
    mgr = get_integration_manager()
    mgr.apply_integrations()
    try:
        yield mgr
    finally:
        try:
            mgr.uninstrument_all()
        except Exception:
            pass
        tp_trace._reset_for_testing()
        settings.ROOT_URLCONF = orig_urlconf
        settings.MIDDLEWARE = orig_mw
        clear_url_caches()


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


@pytest.mark.parametrize("sampled", [False, True])
def test_view_wrappers_direct_sampling_parity_and_skip_before_creation(monkeypatch, sampled):
    provider = TracerProvider(sampler=ALWAYS_ON if sampled else RecordOnlySampler())
    captured = SpanCapture()
    provider.add_span_processor(RouteEnrichingSpanProcessor())
    provider.add_span_processor(captured)
    provider.add_span_processor(RequestBreakdownSpanProcessor())
    tracer = provider.get_tracer("test")
    monkeypatch.setattr(tracing, "get_tracer", lambda name: tracer)

    traced_span_calls = []
    orig_traced_span = django_view_mod.traced_span

    def spy_traced_span(*args, **kwargs):
        traced_span_calls.append(args[0] if args else kwargs.get("name"))
        return orig_traced_span(*args, **kwargs)

    build_plan_calls = []
    orig_build_dispatch_plan = django_view_mod._build_dispatch_plan

    def spy_build_dispatch_plan(*args, **kwargs):
        build_plan_calls.append(True)
        return orig_build_dispatch_plan(*args, **kwargs)

    apply_tags_calls = []
    orig_apply_tags = django_view_mod._apply_tags

    def spy_apply_tags(*args, **kwargs):
        apply_tags_calls.append(True)
        return orig_apply_tags(*args, **kwargs)

    monkeypatch.setattr(django_view_mod, "traced_span", spy_traced_span)
    monkeypatch.setattr(django_view_mod, "_build_dispatch_plan", spy_build_dispatch_plan)
    monkeypatch.setattr(django_view_mod, "_apply_tags", spy_apply_tags)

    class CustomAPIView:
        action = "list"

        def setup(self, req):
            req.was_setup = True

        def list(self, req):
            observations["route_in_handler"] = get_current_route()
            observations["view_in_handler"] = get_current_view()
            observations["tags_in_handler"] = get_current_tags()
            with tracer.start_as_current_span(
                "SELECT",
                kind=SpanKind.CLIENT,
                attributes={"normalized.service": "postgres", "db.system": "postgresql", "db.instance": "default"},
            ):
                pass
            with tracer.start_as_current_span(
                "GET",
                kind=SpanKind.CLIENT,
                attributes={"normalized.service": "redis", "db.system": "redis"},
            ):
                pass
            return DeferredResponse()

        def dispatch(self, req):
            return self.list(req)

    class DeferredResponse:
        template_name = "orders.html"
        is_rendered = False

        def render(self):
            self.is_rendered = True
            return "rendered-orders"

    CustomAPIView.dispatch.__qualname__ = "APIView.dispatch"
    CustomAPIView.dispatch.__module__ = "rest_framework.views"

    observations = {}
    view_instance = CustomAPIView()
    match = SimpleNamespace(
        route="api/orders/<int:org_id>/",
        url_name="orders-list",
        func=SimpleNamespace(cls=CustomAPIView, actions={"get": "list"}),
    )
    request = SimpleNamespace(path="/api/orders/42/", path_info="/api/orders/42/", method="GET", resolver_match=match)

    def api_dispatch_wrapped(r):
        return traced_view_dispatch(view_instance.dispatch, view_instance, (r,), {})

    api_dispatch_wrapped.__qualname__ = "APIView.dispatch"
    api_dispatch_wrapped.__module__ = "rest_framework.views"

    def raw_get_response(req):
        traced_view_setup(view_instance.setup, view_instance, (req,), {})
        # Simulate DRF APIView.dispatch calling View.dispatch reentrantly
        return traced_view_dispatch(api_dispatch_wrapped, view_instance, (req,), {})

    tag_token = set_request_tag("institute", "acme")
    set_request_tag("institute.subdomain", "acme")
    try:
        with tracer.start_as_current_span(
            "GET /api/orders/<int:org_id>/",
            kind=SpanKind.SERVER,
            attributes={"normalized.service": "django", "normalized.operation": "GET /api/orders/<int:org_id>/"},
        ) as server_span:
            resp = traced_get_response(raw_get_response, None, (request,), {})
    finally:
        reset_request_tags(tag_token)

    assert request.was_setup is True
    assert observations["route_in_handler"] == "/api/orders/<int:org_id>/"
    assert observations["view_in_handler"] == f"{CustomAPIView.__module__}.CustomAPIView.list"
    assert observations["tags_in_handler"] == {"institute": "acme", "institute.subdomain": "acme"}
    assert get_current_route() is None
    assert get_current_view() is None
    assert not _in_view_dispatch.get()

    # _RESPONSE_PARENT_SPANS retains the active parent span for deferred TemplateResponse rendering
    assert resp in _RESPONSE_PARENT_SPANS
    if sampled:
        view_root_span = next(s for s in captured.spans if s.name.startswith("django.view."))
        assert _RESPONSE_PARENT_SPANS[resp].get_span_context().span_id == view_root_span.context.span_id
    else:
        assert _RESPONSE_PARENT_SPANS[resp].get_span_context().span_id == server_span.get_span_context().span_id
    _RESPONSE_PARENT_SPANS.pop(resp, None)

    started_internal = [(n, k) for n, k, _ in captured.started if k == SpanKind.INTERNAL]
    ended_internal = [s for s in captured.spans if s.kind == SpanKind.INTERNAL]
    by_name = {s.name: s for s in captured.spans}
    server = by_name["GET /api/orders/<int:org_id>/"]
    pg = by_name["SELECT"]
    rd = by_name["GET"]

    if sampled:
        assert len(started_internal) == 4
        assert len(ended_internal) == 4
        assert traced_span_calls == [
            "django.view",
            "django.views.generic.base.View.setup",
            "rest_framework.views.APIView.dispatch",
            f"{__name__}.custom_api_view.list",
        ]
        assert len(build_plan_calls) == 1
        assert len(apply_tags_calls) == 2

        view_span = by_name["django.view.CustomAPIView.list"]
        setup_span = by_name["django.views.generic.base.View.setup"]
        dispatch_span = by_name["rest_framework.views.APIView.dispatch"]
        handler_span = by_name[f"{__name__}.custom_api_view.list"]

        assert view_span.parent == server.context
        assert setup_span.parent == view_span.context
        assert dispatch_span.parent == view_span.context
        assert handler_span.parent == dispatch_span.context
        assert pg.parent == handler_span.context
        assert rd.parent == handler_span.context
        assert dispatch_span.attributes["django.view.action"] == "list"
        assert handler_span.attributes["django.view.action"] == "list"
    else:
        assert started_internal == []
        assert ended_internal == []
        assert traced_span_calls == []
        assert build_plan_calls == []
        assert apply_tags_calls == []
        assert pg.parent == server.context
        assert rd.parent == server.context

    for dep in (pg, rd):
        assert dep.context.trace_id == server.context.trace_id
        assert dep.attributes["django.route"] == "/api/orders/<int:org_id>/"
        assert dep.attributes["institute"] == "acme"
        assert dep.attributes["institute.subdomain"] == "acme"

    provider.shutdown()


@pytest.mark.parametrize("sample_rate", [0.0, 1.0])
def test_full_django_wsgi_fixed_duration_breakdown_and_labels(monkeypatch, django_integration_env, sample_rate):
    clock = _ManualClock()
    import opentelemetry.sdk.trace as sdk_trace

    monkeypatch.setattr(sdk_trace, "time_ns", clock)

    exporter = InMemorySpanExporter()
    captured = SpanCapture()
    # Initialize SDK with tp_trace's native RecordOnlySampler (at 0.0) or AlwaysOn (at 1.0)
    tp_trace.init(
        project_name="bench-proj",
        cluster_name="local",
        sample_rate=sample_rate,
        exporter=exporter,
        export_batch=False,
    )
    reader = InMemoryMetricReader()
    cfg = tp_trace.SDKConfig(project_name="bench-proj", cluster_name="local", sample_rate=sample_rate)
    recorder = create_red_metrics_recorder(config=cfg, metric_readers=[reader])
    set_metrics_recorder(recorder)

    provider = otel_trace.get_tracer_provider()
    provider.add_span_processor(captured)

    # Patch CBV view execution with fixed deterministic durations
    orig_cbv_get = SampleCBV.get

    def timed_cbv_get(self, request, item_id=None):
        clock.advance_ms(10)  # pre-dependency Django CPU time
        tracer = otel_trace.get_tracer("test.dep")
        with tracer.start_as_current_span(
            "SELECT",
            kind=SpanKind.CLIENT,
            attributes={"normalized.service": "postgres", "db.system": "postgresql", "db.instance": "default"},
        ):
            clock.advance_ms(40)
        with tracer.start_as_current_span(
            "GET",
            kind=SpanKind.CLIENT,
            attributes={"normalized.service": "redis", "db.system": "redis"},
        ):
            clock.advance_ms(15)
        clock.advance_ms(35)  # post-dependency Django CPU time => total 100ms
        return HttpResponse(f"ok-{item_id}", status=200)

    monkeypatch.setattr(SampleCBV, "get", timed_cbv_get)

    from django.core.handlers.wsgi import WSGIHandler

    handler = WSGIHandler()
    handler.load_middleware()
    factory = RequestFactory()

    try:
        # 1. Standard Django CBV with postgres + redis
        req = factory.get("/items/77/")
        resp = handler.get_response(req)
        assert resp.status_code == 200

        # 2. DRF-style ViewSet
        req_vs = factory.get("/api/orders/")
        resp_vs = handler.get_response(req_vs)
        assert resp_vs.status_code == 200

        # 3. Deferred TemplateResponse
        req_tpl = factory.get("/deferred-template/")
        resp_tpl = handler.get_response(req_tpl)
        assert resp_tpl.status_code == 200
        assert resp_tpl not in _RESPONSE_PARENT_SPANS

        started_internal = [name for name, kind, _ in captured.started if kind == SpanKind.INTERNAL]
        ended_internal = [s.name for s in captured.spans if s.kind == SpanKind.INTERNAL]
        server_spans = [s for s in captured.spans if s.kind == SpanKind.SERVER]
        client_spans = [s for s in captured.spans if s.kind == SpanKind.CLIENT]

        assert len(server_spans) == 3
        assert len(client_spans) == 3  # 2 from CBV + 1 from ViewSet

        if sample_rate == 0.0:
            # Verify via SpanCapture (before exporter filtering) that zero INTERNAL spans were created
            assert started_internal == []
            assert ended_internal == []
            # Exporter keeps only SERVER + CLIENT spans for spanmetrics
            exported = exporter.get_finished_spans()
            assert len(exported) == 6
            assert all(s.kind in (SpanKind.SERVER, SpanKind.CLIENT) for s in exported)
        else:
            assert "django.view" in started_internal
            assert any(n.startswith("django.view.") for n in ended_internal)
            assert "django.views.generic.base.View.setup" in ended_internal
            assert any(n.endswith(".dispatch") for n in ended_internal)
            assert any(n.endswith(".sample_cbv.get") for n in ended_internal)
            assert any(n.endswith(".sample_view_set.list") for n in ended_internal)
            assert "django.template.response.TemplateResponse.render" in ended_internal
            assert len(started_internal) == len(ended_internal)

        # Verify route and tenant attribution preserved on SERVER & dependency CLIENT spans
        cbv_server = next(s for s in server_spans if s.attributes.get("django.route") == "/items/<int:item_id>/")
        assert cbv_server.attributes["institute"] == "acme"
        assert cbv_server.attributes["institute.subdomain"] == "acme"

        cbv_clients = [s for s in client_spans if s.context.trace_id == cbv_server.context.trace_id]
        assert {s.name for s in cbv_clients} == {"SELECT", "GET"}
        for cs in cbv_clients:
            assert cs.attributes["django.route"] == "/items/<int:item_id>/"
            assert cs.attributes["institute"] == "acme"
            assert cs.attributes["institute.subdomain"] == "acme"

        # Verify RequestBreakdownSpanProcessor output for fixed 100ms CBV fixture is identical
        metrics_data = reader.get_metrics_data()
        breakdown_points = []
        for rm in metrics_data.resource_metrics:
            for sm in rm.scope_metrics:
                for metric in sm.metrics:
                    if metric.name == "apm_request_time_breakdown_milliseconds_total":
                        breakdown_points.extend(metric.data.data_points)

        by_dep = {}
        for dp in breakdown_points:
            dep = dp.attributes["dependency"]
            by_dep[dep] = by_dep.get(dep, 0.0) + dp.value
        assert by_dep["postgres / default"] == pytest.approx(40.0)
        assert by_dep["redis"] == pytest.approx(15.0)
        assert by_dep["django"] == pytest.approx(45.0)
    finally:
        monkeypatch.setattr(SampleCBV, "get", orig_cbv_get)
        set_metrics_recorder(None)
        recorder.shutdown()


def test_unsampled_view_wrappers_preserve_exceptions_and_unknown_sampling(monkeypatch):
    # 1. Unknown / non-recording sampling decisions preserve existing behavior
    drop_provider = TracerProvider(sampler=ALWAYS_OFF)
    drop_capture = SpanCapture()
    drop_provider.add_span_processor(drop_capture)
    drop_tracer = drop_provider.get_tracer("test.drop")
    monkeypatch.setattr(tracing, "get_tracer", lambda name: drop_tracer)

    class SimpleCBV:
        def setup(self, req):
            return "setup-ok"

        def get(self, req):
            return "get-ok"

        def dispatch(self, req):
            return self.get(req)

    cbv = SimpleCBV()
    req = SimpleNamespace(path="/drop/", method="GET")

    # Outside any active span (INVALID_SPAN -> sampling decision unknown)
    assert tracing.has_unsampled_recording_parent() is False
    assert traced_view_setup(cbv.setup, cbv, (req,), {}) == "setup-ok"
    assert traced_view_dispatch(cbv.dispatch, cbv, (req,), {}) == "get-ok"
    assert traced_get_response(lambda r: "resp-ok", None, (req,), {}) == "resp-ok"
    assert drop_capture.started == []

    # Inside non-recording Decision.DROP parent
    with drop_tracer.start_as_current_span("GET /drop/", kind=SpanKind.SERVER):
        assert tracing.has_unsampled_recording_parent() is False
        assert traced_view_setup(cbv.setup, cbv, (req,), {}) == "setup-ok"
        assert traced_view_dispatch(cbv.dispatch, cbv, (req,), {}) == "get-ok"
        assert traced_get_response(lambda r: "resp-ok", None, (req,), {}) == "resp-ok"
    assert drop_capture.started == []
    drop_provider.shutdown()

    # 2. Exceptions inside unsampled view calls propagate intact and reset route/view context
    rec_provider = TracerProvider(sampler=RecordOnlySampler())
    rec_capture = SpanCapture()
    rec_provider.add_span_processor(rec_capture)
    rec_tracer = rec_provider.get_tracer("test.rec")
    monkeypatch.setattr(tracing, "get_tracer", lambda name: rec_tracer)

    class FailingView:
        def get(self, req):
            assert get_current_route() == "/boom/"
            assert get_current_view() == f"{__name__}.FailingView.get"
            raise RuntimeError("view exploded")

        def dispatch(self, req):
            return self.get(req)

    fview = FailingView()
    freq = SimpleNamespace(
        path="/boom/",
        path_info="/boom/",
        method="GET",
        resolver_match=SimpleNamespace(route="boom/", url_name="boom", func=SimpleNamespace(cls=FailingView)),
    )

    with rec_tracer.start_as_current_span("GET /boom/", kind=SpanKind.SERVER):
        with pytest.raises(RuntimeError, match="view exploded"):
            traced_get_response(
                lambda r: traced_view_dispatch(fview.dispatch, fview, (r,), {}),
                None,
                (freq,),
                {},
            )

    assert get_current_route() is None
    assert get_current_method() is None
    assert get_current_view() is None
    assert not _in_view_dispatch.get()
    assert [n for n, k, _ in rec_capture.started if k == SpanKind.INTERNAL] == []
    rec_provider.shutdown()
