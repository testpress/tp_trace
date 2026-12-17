"""View span — wraps BaseHandler._get_response, View.dispatch, and resolves view name/route."""

import functools
import re
import weakref
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Mapping, Optional, Tuple

from opentelemetry.trace import SpanKind, get_current_span

from tp_trace.config_access import get_config as _get_config, set_config as set_config
from tp_trace.route_context import (
    current_method,
    current_route,
    current_view,
    reset_request_route,
    reset_request_view,
    set_request_route,
    set_request_view,
)
from tp_trace.safety import safe_enrich, safe_set_attribute, safe_update_name
from tp_trace.tracing import has_unsampled_recording_parent, traced_span

from .request import _request_method, _resolve_request_route_and_view

_in_view_dispatch: ContextVar[bool] = ContextVar("in_view_dispatch", default=False)
_RESPONSE_PARENT_SPANS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()

_VIEW_SETUP_ATTRS: Mapping[str, Any] = MappingProxyType(
    {
        "span.type": "web",
        "component": "django",
        "django.view.method": "setup",
        "resource.name": "django.views.generic.base.View.setup",
    }
)


def traced_get_response(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    request = args[0] if args else kwargs.get("request")
    if request is None:
        return wrapped(*args, **kwargs)

    if has_unsampled_recording_parent():
        return _run_unsampled_get_response(wrapped, request, args, kwargs)

    try:
        initial_route = getattr(request, "path", "/")
    except Exception:
        initial_route = "/"

    with traced_span(
        "django.view",
        kind=SpanKind.INTERNAL,
        attributes={"span.type": "web", "component": "django", "django.view": "view", "http.route": initial_route},
        tracer_name="tp_trace.django",
    ) as span:
        _apply_tags(span)
        method, route_token, view_token = _bind_get_response_context(request, initial_route)

        try:
            response = wrapped(*args, **kwargs)
        except Exception:
            try:
                norm_route, _, _ = _resolve_request_route_and_view(request, initial_route, method)
            except Exception:
                norm_route = initial_route
            if norm_route and norm_route != "__unmatched__":
                safe_set_attribute(span, "http.route", norm_route)
            raise
        finally:
            _unbind_request_context(route_token, view_token)

        # Post-application enrichment must never alter the result. Each step
        # degrades independently so a failure here cannot affect what the
        # application returned.
        try:
            norm_route, _, raw_view_name = _resolve_request_route_and_view(request, initial_route, method)
        except Exception:
            norm_route, raw_view_name = initial_route, "view"

        safe_update_name(span, f"django.view.{raw_view_name}")
        safe_set_attribute(span, "django.view", raw_view_name)
        safe_set_attribute(span, "django.view.name", raw_view_name)
        safe_set_attribute(span, "resource.name", raw_view_name)
        safe_set_attribute(span, "http.route", norm_route)
        safe_set_attribute(span, "http.request.method", method.upper())
        _bind_response_parent(response)
        return response


def traced_view_setup(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    if has_unsampled_recording_parent():
        return wrapped(*args, **kwargs)
    with traced_span(
        "django.views.generic.base.View.setup",
        kind=SpanKind.INTERNAL,
        attributes=_VIEW_SETUP_ATTRS,
        tracer_name="tp_trace.django",
    ):
        return wrapped(*args, **kwargs)


def traced_view_dispatch(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    if _in_view_dispatch.get():
        return wrapped(*args, **kwargs)

    token = _in_view_dispatch.set(True)
    try:
        if has_unsampled_recording_parent():
            return _run_unsampled_dispatch(wrapped, instance, args, kwargs)

        # Planning is a single guarded phase: a failure anywhere in it falls back to
        # a plain dispatch rather than partially instrumenting the view.
        try:
            plan = _build_dispatch_plan(instance, wrapped, args, kwargs)
        except Exception:
            plan = None
        if plan is None:
            return wrapped(*args, **kwargs)

        view_cls_name = plan.attrs.get("django.view.class") or "View"
        exact_view = f"{view_cls_name}.{plan.handler_method}" if plan.handler_method else view_cls_name
        view_token = set_request_view(exact_view) if current_view.get() != exact_view else None
        route_token = None
        try:
            with traced_span(
                plan.span_name, kind=SpanKind.INTERNAL, attributes=plan.attrs, tracer_name="tp_trace.django"
            ) as dispatch_span:
                _apply_tags(dispatch_span)
                if plan.action:
                    safe_set_attribute(dispatch_span, "django.view.action", str(plan.action))

                request = args[0] if args else kwargs.get("request")
                norm_route, route_token = _bind_dispatch_route(request)
                if norm_route:
                    safe_set_attribute(dispatch_span, "http.route", norm_route)

                if plan.handler is None:
                    res = wrapped(*args, **kwargs)
                    _bind_response_parent(res)
                    return res

                return _invoke_with_traced_handler(instance, wrapped, args, kwargs, plan)
        finally:
            _unbind_request_context(route_token, view_token)
    finally:
        _in_view_dispatch.reset(token)


def _run_unsampled_get_response(wrapped: Callable, request: Any, args: Any, kwargs: Any) -> Any:
    try:
        initial_route = getattr(request, "path", "/")
    except Exception:
        initial_route = "/"
    _, route_token, view_token = _bind_get_response_context(request, initial_route)
    try:
        response = wrapped(*args, **kwargs)
    finally:
        _unbind_request_context(route_token, view_token)
    _bind_response_parent(response)
    return response


def _run_unsampled_dispatch(wrapped: Callable, instance: Any, args: Any, kwargs: Any) -> Any:
    try:
        target = _resolve_dispatch_target(instance, args, kwargs)
    except Exception:
        target = None
    if target is None:
        return wrapped(*args, **kwargs)
    _, _, full_view_name, request, _, _, handler_method, _ = target
    exact_view = f"{full_view_name}.{handler_method}" if handler_method else full_view_name
    view_token = set_request_view(exact_view) if current_view.get() != exact_view else None
    route_token = None
    try:
        _, route_token = _bind_dispatch_route(request)
        res = wrapped(*args, **kwargs)
        _bind_response_parent(res)
        return res
    finally:
        _unbind_request_context(route_token, view_token)


def _bind_get_response_context(request: Any, initial_route: str) -> Tuple[str, Any, Any]:
    try:
        method = _request_method(request)
    except Exception:
        method = "GET"
    try:
        pre_route, resolved_view, _ = _resolve_request_route_and_view(request, initial_route, method)
    except Exception:
        pre_route, resolved_view = initial_route, None
    route_token = (
        set_request_route(pre_route, method)
        if pre_route
        and pre_route != "__unmatched__"
        and (current_route.get() != pre_route or current_method.get() != method)
        else None
    )
    view_token = set_request_view(resolved_view) if resolved_view and current_view.get() != resolved_view else None
    return method, route_token, view_token


def _bind_dispatch_route(request: Any) -> Tuple[Optional[str], Any]:
    if request is None:
        return None, None
    try:
        initial_route = getattr(request, "path", "/")
    except Exception:
        initial_route = "/"
    try:
        req_method = _request_method(request)
    except Exception:
        req_method = "GET"
    try:
        norm_route, _, _ = _resolve_request_route_and_view(request, initial_route, req_method)
    except Exception:
        norm_route = "__unmatched__"
    if norm_route and norm_route != "__unmatched__":
        if current_route.get() != norm_route or current_method.get() != req_method:
            return norm_route, set_request_route(norm_route, req_method)
        return norm_route, None
    return None, None


def _unbind_request_context(route_token: Any, view_token: Any) -> None:
    if view_token is not None:
        reset_request_view(view_token)
    if route_token is not None:
        reset_request_route(route_token)


def _bind_response_parent(response: Any) -> None:
    try:
        if response is not None and hasattr(response, "render") and not getattr(response, "is_rendered", False):
            curr = get_current_span()
            if curr and curr.is_recording():
                _RESPONSE_PARENT_SPANS[response] = curr
    except Exception:
        pass


def _apply_tags(span):
    """Apply configured tags. Self-contained: never raises, never blocks.

    Callers run this *before* the application call, so the config lookup is
    guarded here rather than at each call site.
    """
    try:
        cfg = _get_config()
    except Exception:
        cfg = None
    if cfg and cfg.tags:
        safe_enrich(span, cfg.tags)


@functools.lru_cache(maxsize=512)
def _to_snake_case(name: str) -> str:
    """Convert CamelCase view class name to snake_case (memoized for high throughput)."""
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def _resolve_dispatch_owner(wrapped: Callable, fallback: str) -> str:
    """Best-effort owner of a dispatch method (e.g. rest_framework.views.APIView)."""
    qualname = getattr(wrapped, "__qualname__", "")
    if not qualname or "." not in qualname:
        return fallback
    owner_name = qualname.rsplit(".", 1)[0]
    owner_mod = getattr(wrapped, "__module__", "")
    if owner_mod and owner_mod != "builtins":
        return f"{owner_mod}.{owner_name}"
    return fallback


@dataclass(frozen=True)
class _DispatchPlan:
    """Everything ``traced_view_dispatch`` needs, decided before the app runs.

    Handler fields are ``None`` when there is no instrumentable handler, so
    callers never have to probe for missing keys.
    """

    span_name: str
    attrs: Mapping[str, Any]
    action: Optional[str]
    handler: Optional[Callable]
    handler_method: Optional[str] = None
    method: Optional[str] = None
    handler_span_name: Optional[str] = None
    handler_attrs: Optional[Mapping[str, Any]] = None


@functools.lru_cache(maxsize=512)
def _get_dispatch_metadata(view_cls: str, full_view_name: str, dispatch_cls: str) -> Tuple[str, Mapping[str, Any]]:
    dispatch_span_name = f"{dispatch_cls}.dispatch"
    dispatch_attrs = MappingProxyType(
        {
            "span.type": "web",
            "component": "django",
            "django.view.class": full_view_name,
            "django.view.name": view_cls,
            "django.view.method": "dispatch",
            "resource.name": dispatch_span_name,
        }
    )
    return dispatch_span_name, dispatch_attrs


@functools.lru_cache(maxsize=512)
def _get_handler_metadata(
    view_module: str,
    view_cls: str,
    full_view_name: str,
    handler_method: str,
    action_str: Optional[str],
) -> Tuple[str, Mapping[str, Any]]:
    try:
        snake_cls = _to_snake_case(view_cls)
    except Exception:
        snake_cls = view_cls
    handler_span_name = (
        f"{view_module}.{snake_cls}.{handler_method}" if view_module else f"{snake_cls}.{handler_method}"
    )
    attrs = {
        "span.type": "web",
        "component": "django",
        "django.view.class": full_view_name,
        "django.view.name": view_cls,
        "django.view.method": handler_method,
        "resource.name": handler_span_name,
    }
    if action_str:
        attrs["django.view.action"] = action_str
    return handler_span_name, MappingProxyType(attrs)


def _resolve_dispatch_target(
    instance: Any, args: Any, kwargs: Any
) -> Tuple[str, str, str, Any, str, Any, Optional[str], Optional[Callable]]:
    """Extract the view class, request, and candidate handler for a dispatch call."""
    try:
        view_cls = getattr(instance.__class__, "__name__", "View")
    except Exception:
        view_cls = "View"
    try:
        view_module = getattr(instance.__class__, "__module__", "")
    except Exception:
        view_module = ""
    try:
        full_view_name = f"{view_module}.{view_cls}" if view_module else view_cls
    except Exception:
        full_view_name = view_cls

    request = args[0] if args else kwargs.get("request")
    try:
        method = _request_method(request)
    except Exception:
        method = "GET"
    method = method.lower() if isinstance(method, str) else "get"

    try:
        action = getattr(instance, "action", None)
    except Exception:
        action = None
    handler_method: Optional[str] = action if action and hasattr(instance, action) else method
    if handler_method:
        try:
            handler = getattr(instance, handler_method, None)
        except Exception:
            handler = None
    else:
        handler = None
    if not (handler and callable(handler) and not getattr(handler, "_tp_traced", False)):
        handler = None
        handler_method = None

    return view_module, view_cls, full_view_name, request, method, action, handler_method, handler


def _build_dispatch_plan(instance: Any, wrapped: Callable, args: Any, kwargs: Any) -> _DispatchPlan:
    """Prepare everything ``traced_view_dispatch`` needs before the app runs.

    Introspection of a Django view is not guaranteed to be safe: views may use
    properties, descriptors, or dynamic ``__getattribute__``. Building the plan
    in one function means a single guard covers the whole phase, instead of
    wrapping each lookup and risking a half-applied plan that blocks dispatch.
    """
    view_module, view_cls, full_view_name, _, method, action, handler_method, handler = _resolve_dispatch_target(
        instance, args, kwargs
    )
    try:
        dispatch_cls = _resolve_dispatch_owner(wrapped, full_view_name)
    except Exception:
        dispatch_cls = full_view_name

    dispatch_span_name, dispatch_attrs = _get_dispatch_metadata(view_cls, full_view_name, dispatch_cls)

    if handler is None or handler_method is None:
        return _DispatchPlan(span_name=dispatch_span_name, attrs=dispatch_attrs, action=action, handler=None)

    action_str = str(action) if action else None
    handler_span_name, handler_attrs = _get_handler_metadata(
        view_module, view_cls, full_view_name, handler_method, action_str
    )

    return _DispatchPlan(
        span_name=dispatch_span_name,
        attrs=dispatch_attrs,
        action=action,
        handler=handler,
        handler_method=handler_method,
        method=method,
        handler_span_name=handler_span_name,
        handler_attrs=handler_attrs,
    )


def _invoke_with_traced_handler(instance: Any, wrapped: Callable, args: Any, kwargs: Any, plan: _DispatchPlan) -> Any:
    handler = plan.handler
    handler_span_name = plan.handler_span_name
    handler_attrs = plan.handler_attrs
    handler_method = plan.handler_method
    method = plan.method
    if handler is None or handler_method is None or handler_span_name is None:
        res = wrapped(*args, **kwargs)
        _bind_response_parent(res)
        return res

    def _traced_handler(*h_args, **h_kwargs):
        with traced_span(
            handler_span_name,
            kind=SpanKind.INTERNAL,
            attributes=handler_attrs,
            tracer_name="tp_trace.django",
        ):
            h_res = handler(*h_args, **h_kwargs)
            _bind_response_parent(h_res)
            return h_res

    setattr(_traced_handler, "_tp_traced", True)
    try:
        orig_action_handler = getattr(instance, handler_method, None)
    except Exception:
        orig_action_handler = None
    if method and method != handler_method:
        try:
            orig_method_handler = getattr(instance, method, None)
        except Exception:
            orig_method_handler = None
    else:
        orig_method_handler = None
    inst_dict = getattr(instance, "__dict__", None)
    had_action_in_dict = inst_dict is not None and handler_method in inst_dict
    had_method_in_dict = inst_dict is not None and method is not None and method in inst_dict

    try:
        setattr(instance, handler_method, _traced_handler)
    except Exception:
        pass
    if orig_method_handler is not None and method is not None:
        try:
            setattr(instance, method, _traced_handler)
        except Exception:
            pass
    try:
        res = wrapped(*args, **kwargs)
        _bind_response_parent(res)
        return res
    finally:
        if had_action_in_dict:
            if orig_action_handler is not None:
                try:
                    setattr(instance, handler_method, orig_action_handler)
                except Exception:
                    pass
        else:
            try:
                delattr(instance, handler_method)
            except Exception:
                pass

        if orig_method_handler is not None and method is not None:
            if had_method_in_dict:
                try:
                    setattr(instance, method, orig_method_handler)
                except Exception:
                    pass
            else:
                try:
                    delattr(instance, method)
                except Exception:
                    pass
