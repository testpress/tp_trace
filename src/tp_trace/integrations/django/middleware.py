"""Middleware spans — traces each class-based middleware's __call__ and process_* hooks.

Produces exact Datadog APM waterfall hierarchy:
- <module>.<MiddlewareClass>.__call__
  - <module>.<MiddlewareClass>.process_request
  - (downstream middleware chain / view)
  - <module>.<MiddlewareClass>.process_response
"""

from contextvars import ContextVar
import functools
import logging
from typing import Any, Callable, Optional

from opentelemetry.trace import SpanKind

from tp_trace.config_access import get_config as _get_config, set_config as set_config
from tp_trace.tracing import has_unsampled_recording_parent, traced_span

logger = logging.getLogger("tp_trace.integrations.django.middleware")


def _inspect_and_propagate_request_tags(request: Any) -> None:
    """Auto-detect tenant / institute context on the request and propagate to all child spans."""
    try:
        institute = getattr(request, "institute", None)
        if institute:
            subdomain = getattr(institute, "subdomain", None)
            if subdomain:
                sub = str(subdomain)
                from tp_trace.route_context import current_tags, ensure_request_tags

                tags = current_tags.get()
                if tags is not None and tags.get("institute.subdomain") == sub and tags.get("institute") == sub:
                    return
                ensure_request_tags({"institute.subdomain": sub, "institute": sub})
    except Exception:
        pass


def _inspect_request_args(args: Any) -> None:
    if not args:
        return
    first = args[0]
    if hasattr(first, "META") or hasattr(first, "path"):
        _inspect_and_propagate_request_tags(first)
        return
    for arg in args[1:]:
        if hasattr(arg, "META") or hasattr(arg, "path"):
            _inspect_and_propagate_request_tags(arg)
            break


_HOOK_METHODS = (
    "__call__",
    "process_request",
    "process_view",
    "process_response",
    "process_exception",
    "process_template_response",
)


def _make_hook_wrapper(integration: Optional[Any], mw_path: str, mw_short: str, method_name: str):
    span_name = f"{mw_path}.{method_name}"

    def _wrapper(wrapped_call: Callable, inst: Any, a: Any, k: Any):
        if integration is not None and not getattr(integration, "_instrumented", False):
            return wrapped_call(*a, **k)
        if has_unsampled_recording_parent():
            res = wrapped_call(*a, **k)
            _inspect_request_args(a)
            return res

        attrs = {
            "span.type": "web",
            "component": "django",
            "django.middleware": mw_path,
            "django.middleware.name": mw_short,
            "django.middleware.method": method_name,
            "resource.name": span_name,
        }
        try:
            cfg = _get_config()
        except Exception:
            cfg = None
        if cfg and cfg.tags:
            try:
                attrs.update(cfg.tags)
            except Exception:
                pass

        with traced_span(span_name, kind=SpanKind.INTERNAL, attributes=attrs, tracer_name="tp_trace.django"):
            res = wrapped_call(*a, **k)
            _inspect_request_args(a)
            return res

    return _wrapper


def _make_traced_middleware_factory(integration, mw_path, factory):
    """Wrap a function-based middleware factory so its returned callable is traced."""
    mw_short = mw_path.rsplit(".", 1)[-1]
    span_name = f"{mw_path}.__call__"

    @functools.wraps(factory)
    def traced_factory(get_response):
        inner = factory(get_response)
        if not callable(inner):
            return inner

        @functools.wraps(inner)
        def traced_get_response(request):
            if integration is not None and not getattr(integration, "_instrumented", False):
                return inner(request)
            if has_unsampled_recording_parent():
                res = inner(request)
                _inspect_and_propagate_request_tags(request)
                return res

            attrs = {
                "span.type": "web",
                "component": "django",
                "django.middleware": mw_path,
                "django.middleware.name": mw_short,
                "django.middleware.method": "__call__",
                "resource.name": span_name,
            }
            try:
                cfg = _get_config()
            except Exception:
                cfg = None
            if cfg and cfg.tags:
                try:
                    attrs.update(cfg.tags)
                except Exception:
                    pass
            with traced_span(span_name, kind=SpanKind.INTERNAL, attributes=attrs, tracer_name="tp_trace.django"):
                res = inner(request)
                _inspect_and_propagate_request_tags(request)
                return res

        return traced_get_response

    return traced_factory


_active_middleware_integration: ContextVar[Optional[Any]] = ContextVar("active_middleware_integration", default=None)
_orig_handler_base_import_string: Optional[Callable] = None


def _finalize_unended_root_span(official_middleware: Any, request: Any, exc: BaseException) -> None:
    """Ensure root SERVER span is finalized and exported if an unhandled BaseException escapes.

    Must never prevent exception propagation, alter application data, or modify the request.
    """
    try:
        meta = getattr(request, "META", None)
        if not isinstance(meta, dict):
            return

        span_key = getattr(official_middleware, "_environ_span_key", None)
        activation_key = getattr(official_middleware, "_environ_activation_key", None)

        span = meta.pop(span_key, None) if span_key else None
        activation = meta.pop(activation_key, None) if activation_key else None

        if span is not None and getattr(span, "is_recording", lambda: False)():
            from opentelemetry.trace import Status, StatusCode
            from tp_trace.safety import safe_record_exception, safe_set_attribute

            # OTel's use_span activation.__exit__ records exception events for instances
            # of Exception, but ignores non-Exception BaseExceptions (e.g. SystemExit).
            # Avoid duplicate events by only recording manually when not an Exception or when activation is missing.
            if activation is None or not isinstance(exc, Exception):
                safe_record_exception(span, exc)
            safe_set_attribute(span, "error", True)
            try:
                span.set_status(Status(StatusCode.ERROR, str(exc)))
            except Exception:
                pass

            from tp_trace.integrations.django.request import (
                _apply_sanitized_url_attributes,
                _normalize_route,
            )
            from tp_trace.route_context import get_current_route

            method = getattr(request, "method", "HTTP")
            path = getattr(request, "path", "")

            # Sanitize raw URL, query parameters, and target attributes according to query_mode
            _apply_sanitized_url_attributes(span, request, path=path)

            status_code = 500
            try:
                norm_route = _normalize_route(request, path)
            except Exception:
                norm_route = "__unmatched__"
            if not norm_route or norm_route == "__unmatched__":
                current_ctx_route = get_current_route()
                if current_ctx_route and current_ctx_route != "__unmatched__":
                    norm_route = current_ctx_route

            if norm_route and norm_route != "__unmatched__":
                final_route = norm_route
                final_name = f"{method} {norm_route}"
                safe_set_attribute(span, "django.route", norm_route)
            else:
                final_route = str(status_code)
                final_name = f"{method} {status_code}"

            if hasattr(span, "update_name"):
                span.update_name(final_name)

            safe_set_attribute(span, "http.route", final_route)
            safe_set_attribute(span, "http.route_template", final_route)
            safe_set_attribute(span, "resource.name", final_name)
            safe_set_attribute(span, "normalized.service", "django")
            safe_set_attribute(span, "normalized.operation", final_name)
            safe_set_attribute(span, "http.status_code", status_code)
            safe_set_attribute(span, "http.response.status_code", status_code)

        if activation is not None:
            try:
                activation.__exit__(type(exc), exc, getattr(exc, "__traceback__", None))
            except Exception:
                pass

        if span is not None and getattr(span, "end_time", None) is None:
            span.end()

        # Clean up any in-flight context variables so they don't leak across requests,
        # but only when _tp_request_context was initialized (ensuring outer scopes remain uncorrupted).
        ctx = getattr(request, "_tp_request_context", None)
        if ctx is not None:
            route_token = ctx[0] if len(ctx) > 0 else None
            view_token = ctx[1] if len(ctx) > 1 else None

            from tp_trace.route_context import (
                reset_request_route,
                reset_request_tags,
                reset_request_view,
            )

            if view_token is not None:
                try:
                    reset_request_view(view_token)
                except Exception:
                    pass
            if route_token is not None:
                try:
                    reset_request_route(route_token)
                except Exception:
                    pass
            try:
                reset_request_tags()
            except Exception:
                pass
            for attr in ("_tp_request_context", "_tp_resolved_route_view"):
                try:
                    delattr(request, attr)
                except Exception:
                    pass
    except Exception:
        # Telemetry failures must never suppress or alter host exception
        pass


def _make_otel_middleware_factory(integration: Any, middleware_class: Any) -> Callable:
    """Keep OTel's middleware intact while scoping policy and owned-instance lifetime.

    NOTE: Asynchronous / ASGI request handling is deliberately deferred for now.
    This middleware wrapper is intentionally synchronous for WSGI. Under ASGI, Django
    executes sync-only middleware via its sync_to_async/async_to_sync adaptors. Native
    async middleware wrapping, coroutine detection, and async context preservation
    across await points are intentionally deferred for future async-stack work.
    """
    owns_instrumentor = integration._installed_django_instrumentor

    @functools.wraps(middleware_class)
    def factory(get_response):
        official_middleware = middleware_class(get_response)

        def middleware(request):
            if not integration._instrumented:
                if owns_instrumentor:
                    return get_response(request)
                return official_middleware(request)

            from tp_trace.propagator import django_extraction_context

            with django_extraction_context(request):
                try:
                    return official_middleware(request)
                except BaseException as exc:
                    _finalize_unended_root_span(official_middleware, request, exc)
                    raise

        # Django registers these separately when it builds the handler chain.
        for name in ("process_view", "process_exception", "process_template_response"):
            hook = getattr(official_middleware, name, None)
            if hook is not None:
                setattr(middleware, name, hook)
        return middleware

    return factory


def _patch_handler_base_import_string() -> None:
    """Safely patch django.core.handlers.base.import_string once with ContextVar guard."""
    global _orig_handler_base_import_string
    try:
        import django.core.handlers.base as handler_base
    except Exception:
        return

    if getattr(handler_base, "_tp_import_string_patched", False):
        return

    orig = getattr(handler_base, "import_string", None)
    if orig is None:
        return

    _orig_handler_base_import_string = orig

    def patched_import_string(dotted_path: str) -> Any:
        obj = orig(dotted_path)
        active_integration = _active_middleware_integration.get()
        if active_integration is not None and dotted_path == OTEL_DJANGO_MIDDLEWARE:
            return _make_otel_middleware_factory(active_integration, obj)
        if active_integration is not None and not isinstance(obj, type) and callable(obj):
            return _make_traced_middleware_factory(active_integration, dotted_path, obj)
        return obj

    handler_base.import_string = patched_import_string
    handler_base._tp_import_string_patched = True


def unpatch_handler_base_import_string() -> None:
    """Restore original django.core.handlers.base.import_string."""
    global _orig_handler_base_import_string
    try:
        import django.core.handlers.base as handler_base

        if getattr(handler_base, "_tp_import_string_patched", False):
            if _orig_handler_base_import_string is not None:
                handler_base.import_string = _orig_handler_base_import_string
            delattr(handler_base, "_tp_import_string_patched")
            _orig_handler_base_import_string = None
    except Exception:
        pass


def _instrument_class_middleware(integration, middleware_list):
    try:
        from django.conf import settings
        from django.utils.module_loading import import_string

        if middleware_list is None:
            middleware_list = getattr(settings, "MIDDLEWARE", None) or getattr(settings, "MIDDLEWARE_CLASSES", [])

        for middleware_path in middleware_list:
            if middleware_path in integration._wrapped_middleware:
                continue
            if "opentelemetry.instrumentation.django" in middleware_path:
                integration._wrapped_middleware.add(middleware_path)
                continue
            try:
                middleware = import_string(middleware_path)
                if not isinstance(middleware, type):
                    integration._wrapped_middleware.add(middleware_path)
                    continue

                middleware_short = middleware_path.rsplit(".", 1)[-1]

                for method_name in _HOOK_METHODS:
                    if hasattr(middleware, method_name):
                        attr = getattr(middleware, method_name, None)
                        if callable(attr):
                            try:
                                integration.wrap(
                                    middleware,
                                    method_name,
                                    _make_hook_wrapper(integration, middleware_path, middleware_short, method_name),
                                )
                            except Exception as exc:
                                logger.debug("Failed to wrap %s on %s: %s", method_name, middleware_path, exc)

                integration._wrapped_middleware.add(middleware_path)
            except Exception as exc:
                logger.debug("Failed to instrument middleware %s: %s", middleware_path, exc)
    except Exception as exc:
        logger.debug("Middleware instrumentation post-load failed: %s", exc)


OTEL_DJANGO_MIDDLEWARE = "opentelemetry.instrumentation.django.middleware.otel_middleware._DjangoMiddleware"


def ensure_otel_middleware_in_settings(integration: Optional[Any] = None) -> bool:
    """Ensure OpenTelemetry's _DjangoMiddleware is at index 0 of settings.MIDDLEWARE."""
    try:
        from django.conf import settings

        if not getattr(settings, "configured", False):
            return False

        mw_setting = (
            "MIDDLEWARE"
            if hasattr(settings, "MIDDLEWARE") and getattr(settings, "MIDDLEWARE") is not None
            else "MIDDLEWARE_CLASSES"
        )
        mw_list = getattr(settings, mw_setting, None)
        if mw_list is None:
            return False

        if OTEL_DJANGO_MIDDLEWARE in mw_list:
            if mw_list[0] != OTEL_DJANGO_MIDDLEWARE:
                cleaned = [m for m in mw_list if m != OTEL_DJANGO_MIDDLEWARE]
                cleaned.insert(0, OTEL_DJANGO_MIDDLEWARE)
                final_ordered: Any = tuple(cleaned) if isinstance(mw_list, tuple) else cleaned
                setattr(settings, mw_setting, final_ordered)
                logger.debug("tp_trace: Reordered %s to index 0 of settings.%s", OTEL_DJANGO_MIDDLEWARE, mw_setting)
            return True

        final_mw: Any = (
            (OTEL_DJANGO_MIDDLEWARE,) + tuple(mw_list)
            if isinstance(mw_list, tuple)
            else [OTEL_DJANGO_MIDDLEWARE] + list(mw_list)
        )
        setattr(settings, mw_setting, final_mw)
        if integration is not None:
            integration._injected_otel_middleware = True
        logger.debug("tp_trace: Inserted %s at index 0 of settings.%s", OTEL_DJANGO_MIDDLEWARE, mw_setting)
        return True
    except Exception as exc:
        logger.debug("tp_trace: Failed to ensure _DjangoMiddleware in settings: %s", exc)
        return False


def remove_otel_middleware_from_settings() -> None:
    """Remove OpenTelemetry's _DjangoMiddleware from settings on uninstrument."""
    try:
        from django.conf import settings

        if not getattr(settings, "configured", False):
            return

        for mw_setting in ("MIDDLEWARE", "MIDDLEWARE_CLASSES"):
            mw_list = getattr(settings, mw_setting, None)
            if mw_list and OTEL_DJANGO_MIDDLEWARE in mw_list:
                cleaned_mw: Any = (
                    tuple(m for m in mw_list if m != OTEL_DJANGO_MIDDLEWARE)
                    if isinstance(mw_list, tuple)
                    else [m for m in mw_list if m != OTEL_DJANGO_MIDDLEWARE]
                )
                setattr(settings, mw_setting, cleaned_mw)
    except Exception:
        pass


def _compose_django_hooks(integration: Optional[Any] = None) -> None:
    """Compose tp_trace request and response hooks with any existing host hooks."""
    try:
        from opentelemetry.instrumentation.django.middleware.otel_middleware import _DjangoMiddleware
        from .request import _tp_trace_django_request_hook, _tp_trace_django_response_hook

        curr_req = getattr(_DjangoMiddleware, "_otel_request_hook", None)
        if curr_req != _tp_trace_django_request_hook and not getattr(curr_req, "_tp_composed", False):
            if integration is not None:
                integration._orig_host_request_hook = curr_req
                integration._composed_host_request_hook = True

            def composed_req_hook(span: Any, req: Any) -> None:
                if curr_req is not None:
                    try:
                        curr_req(span, req)
                    except Exception:
                        logger.debug("Host Django request_hook failed", exc_info=True)
                _tp_trace_django_request_hook(span, req)

            composed_req_hook._tp_composed = True  # type: ignore[attr-defined]
            _DjangoMiddleware._otel_request_hook = composed_req_hook

        curr_resp = getattr(_DjangoMiddleware, "_otel_response_hook", None)
        if curr_resp != _tp_trace_django_response_hook and not getattr(curr_resp, "_tp_composed", False):
            if integration is not None:
                integration._orig_host_response_hook = curr_resp
                integration._composed_host_response_hook = True

            def composed_resp_hook(span: Any, req: Any, resp: Any) -> None:
                _tp_trace_django_response_hook(span, req, resp)
                if curr_resp is not None:
                    try:
                        curr_resp(span, req, resp)
                    except Exception:
                        logger.debug("Host Django response_hook failed", exc_info=True)

            composed_resp_hook._tp_composed = True  # type: ignore[attr-defined]
            _DjangoMiddleware._otel_response_hook = composed_resp_hook
    except Exception as exc:
        logger.debug("tp_trace: Failed to compose Django hooks: %s", exc)


def ensure_django_instrumented(integration: Optional[Any] = None) -> bool:
    """Ensure official OpenTelemetry DjangoInstrumentor is instrumented and its middleware is in settings.

    Defers instrumentation when Django settings are not yet configured.
    """
    try:
        from django.conf import settings

        if not getattr(settings, "configured", False):
            logger.debug("tp_trace: Django settings not configured yet; deferring official instrumentation.")
            return False
    except Exception:
        return False

    try:
        from opentelemetry.instrumentation.django import DjangoInstrumentor
        from .request import (
            _tp_trace_django_request_hook,
            _tp_trace_django_response_hook,
        )

        instrumentor = DjangoInstrumentor()
        if not instrumentor.is_instrumented_by_opentelemetry:
            instrumentor.instrument(
                request_hook=_tp_trace_django_request_hook,
                response_hook=_tp_trace_django_response_hook,
            )
            if integration is not None:
                integration._installed_django_instrumentor = True
        else:
            _compose_django_hooks(integration)
    except Exception as exc:
        logger.debug("tp_trace: Failed to instrument official DjangoInstrumentor: %s", exc)

    return ensure_otel_middleware_in_settings(integration)


def make_traced_load_middleware(integration):
    """Factory that captures the DjangoIntegration instance so we can track wrapped middlewares."""
    _patch_handler_base_import_string()

    def traced_load_middleware(wrapped: Callable, instance: Any, args: Any, kwargs: Any):
        if not getattr(integration, "_instrumented", False):
            return wrapped(*args, **kwargs)

        ensure_django_instrumented(integration)

        try:
            from django.conf import settings

            middleware_list = getattr(settings, "MIDDLEWARE", None) or getattr(settings, "MIDDLEWARE_CLASSES", [])
        except Exception:
            middleware_list = []

        token = _active_middleware_integration.set(integration)
        try:
            result = wrapped(*args, **kwargs)
        finally:
            _active_middleware_integration.reset(token)

        try:
            _instrument_class_middleware(integration, middleware_list)
        except Exception as exc:
            logger.debug("Middleware instrumentation post-load failed: %s", exc)

        instance._tp_middleware_instrumented = True
        return result

    return traced_load_middleware
