"""Django request-response tracing middleware / wrapper for BaseHandler.get_response."""

import functools
import inspect
import logging
import re
import time
from typing import Any, Optional, Tuple
from urllib.parse import urlparse

from opentelemetry.trace import StatusCode

from tp_trace.config_access import get_config as _get_config, set_config as set_config
from tp_trace.safety import safe_enrich, safe_set_attribute, safe_set_status
from tp_trace.route_context import (
    current_tags,
    ensure_request_tags,
    get_current_route,
    reset_request_route,
    reset_request_tags,
    reset_request_view,
    set_request_route,
    set_request_view,
)
from tp_trace.sanitize import sanitize_url

logger = logging.getLogger("tp_trace.integrations.django")


@functools.lru_cache(maxsize=256)
def _inspect_takes_response(callback: Any) -> bool:
    try:
        sig = inspect.signature(callback)
        return len(sig.parameters) >= 3
    except (ValueError, TypeError):
        return False


def _callback_takes_response(callback: Any) -> bool:
    """Return True if callback accepts 3 or more arguments, cached by callable."""
    try:
        return _inspect_takes_response(callback)
    except TypeError:
        # Unhashable callable fallback
        try:
            return len(inspect.signature(callback).parameters) >= 3
        except Exception:
            return False


def _apply_static_tags(span: Any) -> None:
    """Apply static tags configured on SDKConfig."""
    try:
        cfg = _get_config()
    except Exception:
        cfg = None
    if cfg and cfg.tags:
        safe_enrich(span, cfg.tags)


def _apply_request_callback(span: Any, request: Any = None, response: Any = None) -> None:
    """Invoke the on_request_span callback. Self-contained: never raises."""
    try:
        cfg = _get_config()
    except Exception:
        cfg = None
    callback = getattr(cfg, "on_request_span", None)
    if callback and request is not None:
        try:
            if response is not None and _callback_takes_response(callback):
                callback(span, request, response)
            else:
                callback(span, request)
        except Exception:
            pass

    try:
        inst = getattr(request, "institute", None)
        if inst and hasattr(inst, "subdomain") and inst.subdomain:
            sub = str(inst.subdomain)
            existing_attrs = getattr(span, "attributes", None)
            if not (existing_attrs and existing_attrs.get("institute.subdomain") == sub):
                safe_set_attribute(span, "institute.subdomain", sub)
            if not (existing_attrs and existing_attrs.get("institute") == sub):
                safe_set_attribute(span, "institute", sub)
            ensure_request_tags({"institute.subdomain": sub, "institute": sub})
    except Exception:
        pass


_PARAM_REGEX = re.compile(r"<(?:[a-zA-Z0-9_]+:)?([a-zA-Z0-9_]+)>")
_NAMED_GROUP_REGEX = re.compile(r"\(\?P<([^>]+)>[^\)]+\)")
_BRACKET_REGEX = re.compile(r"\[[^\]]+\]\+?")
_DIGIT_REGEX = re.compile(r"\\d\+?")
_WORD_REGEX = re.compile(r"\\w\+?")


def _format_trace_id(trace_id_int: int) -> str:
    """Format 128-bit integer trace_id to 32-hex string."""
    return f"{trace_id_int:032x}"


def _format_span_id(span_id_int: int) -> str:
    """Format 64-bit integer span_id to 16-hex string."""
    return f"{span_id_int:016x}"


def _clean_ip(ip: str) -> str:
    """Clean IP by removing port suffix or bracketed IPv6."""
    cleaned = ip.strip()
    if cleaned.startswith("[") and "]" in cleaned:
        cleaned = cleaned[1:].split("]")[0]
    elif ":" in cleaned and cleaned.count(":") == 1:
        cleaned = cleaned.split(":")[0]
    return cleaned.strip()


def _resolve_client_address(request: Any, trusted_proxies: Optional[list] = None) -> Optional[str]:
    """Resolve real client IP address walking X-Forwarded-For right-to-left against trusted proxies."""
    if not hasattr(request, "META") or not isinstance(request.META, dict):
        return None
    remote = request.META.get("REMOTE_ADDR")
    remote_ip = _clean_ip(str(remote)) if remote else None
    if not remote_ip:
        return None

    trusted = set(trusted_proxies or [])
    if not trusted or remote_ip not in trusted:
        return remote_ip

    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if not xff:
        return remote_ip

    raw_hops = [h.strip() for h in str(xff).split(",") if h.strip()]
    if not raw_hops:
        return remote_ip

    # Walk right-to-left: the rightmost hop not in trusted proxies is the real client
    for hop in reversed(raw_hops):
        clean_hop = _clean_ip(hop)
        if clean_hop and clean_hop not in trusted:
            return clean_hop

    return remote_ip


@functools.lru_cache(maxsize=512)
def _clean_regex_pattern(pattern: str) -> str:
    """Clean regex url pattern down to normalized route template (bounded pure cache)."""
    p = str(pattern).lstrip("^").rstrip("$")
    p = _NAMED_GROUP_REGEX.sub(r"<\1>", p)
    p = _PARAM_REGEX.sub(r"<\1>", p)
    # Clean up escaped slashes or dots: \/ -> /, \. -> .
    p = p.replace(r"\/", "/").replace(r"\.", ".")

    # Clean up any leftover regex syntax (e.g. \w+, [0-9]+)
    p = _BRACKET_REGEX.sub("*", p)
    p = _DIGIT_REGEX.sub("*", p)
    p = _WORD_REGEX.sub("*", p)

    if not p:
        return "/"
    if not p.startswith("/"):
        p = f"/{p}"
    return p


@functools.lru_cache(maxsize=512)
def _finalize_route_str(route_str: str) -> str:
    """Shared tail of route normalization.

    Regex-clean a raw URL pattern when needed, then ensure a leading slash.
    Used by both the pre-handler and post-handler route paths so they cannot
    drift apart.
    """
    if "^" in route_str or "(?P<" in route_str or "\\" in route_str or "$" in route_str:
        route_str = _clean_regex_pattern(route_str)
    if route_str and not route_str.startswith("/") and route_str != "__unmatched__":
        route_str = f"/{route_str}"
    return route_str


def _extract_route_from_match(resolver_match: Any) -> Optional[str]:
    if not resolver_match:
        return None
    raw_route = getattr(resolver_match, "route", None)
    if raw_route:
        return _finalize_route_str(str(raw_route))
    if hasattr(resolver_match, "_urlpattern") and hasattr(resolver_match._urlpattern, "pattern"):
        try:
            pat = resolver_match._urlpattern.pattern  # type: ignore
            raw_pattern = pat.regex.pattern if hasattr(pat, "regex") else str(pat)
            return _finalize_route_str(_clean_regex_pattern(raw_pattern))
        except Exception:
            pass
    url_name = getattr(resolver_match, "url_name", None)
    if url_name:
        return _finalize_route_str(str(url_name))
    return None


def _candidate_urlconfs(urlconf: Any = None, request: Any = None) -> list:
    from django.conf import settings

    candidates = []
    if urlconf and urlconf not in candidates:
        candidates.append(urlconf)
    req_urlconf = getattr(request, "urlconf", None) if request else None
    if req_urlconf and req_urlconf not in candidates:
        candidates.append(req_urlconf)

    root_urlconf = getattr(settings, "ROOT_URLCONF", None)
    if root_urlconf and root_urlconf not in candidates:
        candidates.append(root_urlconf)

    for attr in ("TENANT_URLCONF", "PUBLIC_SCHEMA_URLCONF"):
        extra = getattr(settings, attr, None)
        if extra and extra not in candidates:
            candidates.append(extra)

    extra_confs = getattr(settings, "TP_TRACE_EXTRA_URLCONFS", None)
    if isinstance(extra_confs, (list, tuple)):
        for conf in extra_confs:
            if conf and conf not in candidates:
                candidates.append(conf)
    return candidates


def _normalize_route(request, fallback_path: str) -> str:
    """Low-cardinality http.route from resolver_match, never raw URL with IDs."""
    resolver_match = getattr(request, "resolver_match", None)
    route = None
    if resolver_match:
        if getattr(resolver_match, "route", None):
            raw_route = str(resolver_match.route)
            if "^" in raw_route or "(?P<" in raw_route or "\\" in raw_route or "$" in raw_route:
                route = _clean_regex_pattern(raw_route)
            else:
                route = raw_route
        elif hasattr(resolver_match, "_urlpattern") and hasattr(resolver_match._urlpattern, "pattern"):
            try:
                pat = resolver_match._urlpattern.pattern  # type: ignore
                raw_pattern = pat.regex.pattern if hasattr(pat, "regex") else str(pat)
                route = _clean_regex_pattern(raw_pattern)
            except Exception:
                pass
        elif getattr(resolver_match, "url_name", None):
            route = resolver_match.url_name

    # If resolver_match was not populated, try resolving with candidate/request urlconfs
    if not route and request:
        try:
            resolve_path = getattr(request, "path_info", None) or getattr(request, "path", None) or fallback_path
            urlconf = getattr(request, "urlconf", None)
            cand_route = _preresolve_route(resolve_path, urlconf=urlconf, request=request)
            if cand_route and cand_route != "__unmatched__":
                route = cand_route
        except Exception:
            pass

    if not route:
        route = "__unmatched__"
    return _finalize_route_str(str(route))


def _prime_request(span: Any, request: Any) -> Any:
    """Bind the span and trace ids onto the request before the handler runs.

    Returns the span's ``SpanContext`` when it could be read, else ``None``.
    The caller needs those ids for the ``X-Trace-ID`` / ``traceparent``
    response headers, which must survive a failure to bind onto the request.

    This runs *before* the application call, so every step is guarded
    individually. A hostile span object, a request with ``__slots__``, or a
    read-only ``trace_id`` property must degrade to "run the application
    anyway", never prevent it from executing at all.
    """
    try:
        span_ctx = span.get_span_context()
    except Exception:
        span_ctx = None

    try:
        if span_ctx is not None:
            request.trace_id = _format_trace_id(span_ctx.trace_id)
            request.span_id = _format_span_id(span_ctx.span_id)
        _apply_static_tags(span)
    except Exception:
        pass
    return span_ctx


def _preresolve_route(path: str, urlconf: Any = None, request: Any = None) -> str:
    """Best-effort normalized route resolved BEFORE the handler runs.

    Child spans (DB, cache, outgoing HTTP, S3) end before the SERVER span
    learns its route from ``resolver_match``; they read the route published
    from here via context vars instead. Falls back to "__unmatched__" when the
    URLconf cannot resolve it (unmatched URL, Django not fully set up).

    ``path`` must be ``request.path_info`` (SCRIPT_NAME already stripped), which
    is what Django itself resolves against -- passing ``request.path`` fails
    outright on any sub-path mount. ``urlconf`` honours a per-request URLconf
    installed by middleware.
    """
    try:
        from django.urls import resolve
        from django.conf import settings

        candidates = []
        if urlconf and urlconf not in candidates:
            candidates.append(urlconf)
        if request and getattr(request, "urlconf", None) and getattr(request, "urlconf", None) not in candidates:
            candidates.append(getattr(request, "urlconf"))

        root_urlconf = getattr(settings, "ROOT_URLCONF", None)
        if root_urlconf and root_urlconf not in candidates:
            candidates.append(root_urlconf)

        for attr in ("TENANT_URLCONF", "PUBLIC_SCHEMA_URLCONF"):
            extra = getattr(settings, attr, None)
            if extra and extra not in candidates:
                candidates.append(extra)

        extra_confs = getattr(settings, "TP_TRACE_EXTRA_URLCONFS", None)
        if isinstance(extra_confs, (list, tuple)):
            for conf in extra_confs:
                if conf and conf not in candidates:
                    candidates.append(conf)

        for conf in candidates:
            try:
                match = resolve(path, urlconf=conf)
                route = getattr(match, "route", None)
                if not route and hasattr(match, "_urlpattern") and hasattr(match._urlpattern, "pattern"):
                    pat = match._urlpattern.pattern
                    route = pat.regex.pattern if hasattr(pat, "regex") else str(pat)
                elif not route and getattr(match, "url_name", None):
                    route = match.url_name

                if route:
                    return _finalize_route_str(str(route))
            except Exception:
                continue

        return "__unmatched__"
    except Exception:
        return "__unmatched__"


def _format_view_from_match(match: Any, method: str = "") -> Optional[str]:
    if not match:
        return None
    view_func = getattr(match, "func", None)
    cls = getattr(view_func, "cls", getattr(view_func, "view_class", None)) if view_func else None
    req_method = method.lower() if method else ""
    actions = getattr(view_func, "actions", {}) if view_func else {}
    if cls:
        cls_mod = getattr(cls, "__module__", "")
        cls_name = getattr(cls, "__name__", "View")
        prefix = f"{cls_mod}.{cls_name}" if cls_mod and cls_mod != "builtins" else cls_name
        if isinstance(actions, dict) and req_method and req_method in actions:
            return f"{prefix}.{actions[req_method]}"
        if req_method and hasattr(cls, req_method):
            return f"{prefix}.{req_method}"
        return prefix
    if hasattr(match, "_func_path") and match._func_path:
        return str(match._func_path)
    if view_func:
        func_mod = getattr(view_func, "__module__", "")
        func_name = getattr(view_func, "__name__", "")
        if func_mod and func_name and func_mod != "builtins":
            return f"{func_mod}.{func_name}"
        if func_name:
            return str(func_name)
    if getattr(match, "view_name", None):
        return str(match.view_name)
    return None


def _preresolve_view(path: str, urlconf: Any = None, request: Any = None, method: str = "") -> Optional[str]:
    try:
        from django.urls import resolve
        from django.conf import settings

        candidates = []
        if urlconf and urlconf not in candidates:
            candidates.append(urlconf)
        if request and getattr(request, "urlconf", None) and getattr(request, "urlconf", None) not in candidates:
            candidates.append(getattr(request, "urlconf"))

        root_urlconf = getattr(settings, "ROOT_URLCONF", None)
        if root_urlconf and root_urlconf not in candidates:
            candidates.append(root_urlconf)

        for attr in ("TENANT_URLCONF", "PUBLIC_SCHEMA_URLCONF"):
            extra = getattr(settings, attr, None)
            if extra and extra not in candidates:
                candidates.append(extra)

        extra_confs = getattr(settings, "TP_TRACE_EXTRA_URLCONFS", None)
        if isinstance(extra_confs, (list, tuple)):
            for conf in extra_confs:
                if conf and conf not in candidates:
                    candidates.append(conf)

        for conf in candidates:
            try:
                match = resolve(path, urlconf=conf)
                view_str = _format_view_from_match(match, method=method)
                if view_str:
                    return view_str
            except Exception:
                continue
        return None
    except Exception:
        return None


def _extract_short_view_from_match(resolver_match: Any, method: str = "") -> str:
    if not resolver_match:
        return "view"
    view_func = getattr(resolver_match, "func", None)
    cls = None
    if view_func is not None:
        cls = getattr(view_func, "cls", getattr(view_func, "view_class", None))
    actions = getattr(view_func, "actions", {}) if view_func else {}
    req_method = method.lower() if method else ""
    if cls and isinstance(actions, dict) and req_method and req_method in actions:
        return f"{cls.__name__}.{actions[req_method]}"
    elif cls:
        return cls.__name__
    elif hasattr(resolver_match, "_func_path"):
        return str(resolver_match._func_path).split(".")[-1]
    elif view_func and hasattr(view_func, "__name__"):
        return str(view_func.__name__)
    elif getattr(resolver_match, "view_name", None):
        return str(resolver_match.view_name)
    return "view"


def _resolve_view_name(request, method: str) -> str:
    return _extract_short_view_from_match(getattr(request, "resolver_match", None), method)


def _resolve_request_route_and_view(
    request: Any, fallback_path: str = "/", method: Optional[str] = None
) -> Tuple[str, Optional[str], str]:
    """Resolve (route, full_view, short_view) once per (resolver_match, urlconf, path, method)."""
    resolver_match = getattr(request, "resolver_match", None) if request is not None else None
    urlconf = getattr(request, "urlconf", None) if request is not None else None
    resolve_path = (
        (getattr(request, "path_info", None) or getattr(request, "path", None) or fallback_path)
        if request is not None
        else fallback_path
    )
    req_method = method if method is not None else _request_method(request)

    if request is not None:
        cached = getattr(request, "_tp_resolved_route_view", None)
        if cached is not None:
            c_match, c_urlconf, c_path, c_method, c_route, c_full, c_short = cached
            if c_match is resolver_match and c_urlconf == urlconf and c_path == resolve_path and c_method == req_method:
                return c_route, c_full, c_short

    route = "__unmatched__"
    full_view: Optional[str] = None
    short_view = "view"

    if resolver_match is not None:
        extracted = _extract_route_from_match(resolver_match)
        if extracted:
            route = extracted
        full_view = _format_view_from_match(resolver_match, req_method)
        short_view = _extract_short_view_from_match(resolver_match, req_method)
    elif request is not None:
        try:
            from django.urls import resolve

            for conf in _candidate_urlconfs(urlconf, request):
                try:
                    match = resolve(resolve_path, urlconf=conf)
                except Exception:
                    continue
                extracted = _extract_route_from_match(match)
                if extracted:
                    route = extracted
                    full_view = _format_view_from_match(match, req_method)
                    short_view = _extract_short_view_from_match(match, req_method)
                    break
        except Exception:
            pass

    if request is not None:
        try:
            request._tp_resolved_route_view = (
                resolver_match,
                urlconf,
                resolve_path,
                req_method,
                route,
                full_view,
                short_view,
            )
        except Exception:
            pass

    return route, full_view, short_view


# -----------------------------------------------------------------------------
# Official OpenTelemetry DjangoInstrumentor Hooks & Middleware Extensions
# -----------------------------------------------------------------------------


def _apply_sanitized_url_attributes(
    span: Any, request: Any, cfg: Any = None, path: str = "/"
) -> Tuple[str, str, str]:
    """Extract and sanitize URL and query attributes, applying them to the span.

    Returns (sanitized, target_url, url_path).
    """
    try:
        raw_url = request.build_absolute_uri() if hasattr(request, "build_absolute_uri") else path
    except Exception:
        raw_url = path

    if cfg is None:
        try:
            cfg = _get_config()
        except Exception:
            cfg = None
    query_mode = getattr(cfg, "query_mode", "expose") if cfg else "expose"
    sanitized = sanitize_url(raw_url, mode=query_mode)
    url_path = path
    url_query = ""
    try:
        parsed = urlparse(sanitized)
        url_path = parsed.path or path
        url_query = parsed.query
    except Exception:
        pass

    target_url = f"{url_path}?{url_query}" if url_query else url_path

    safe_set_attribute(span, "url.full", sanitized)
    safe_set_attribute(span, "http.url", sanitized)
    safe_set_attribute(span, "url.path", url_path)
    safe_set_attribute(span, "http.target", target_url)

    if query_mode == "strip" or not url_query:
        try:
            from tp_trace.compat.attributes import get_mutable_attributes

            target = get_mutable_attributes(span)
            if target is not None:
                try:
                    target.pop("url.query", None)
                except Exception:
                    try:
                        del target["url.query"]
                    except Exception:
                        pass
            elif hasattr(span, "is_recording") and span.is_recording():
                if hasattr(span, "set_attribute"):
                    try:
                        span.set_attribute("url.query", "")
                    except Exception:
                        pass
        except Exception:
            pass
    else:
        safe_set_attribute(span, "url.query", url_query)

    return sanitized, target_url, url_path


def _tp_trace_django_request_hook(span: Any, request: Any) -> None:
    """Official OTel DjangoInstrumentor request hook.

    Initializes route pre-resolution, sets route contextvars for child spans,
    primes request trace identifiers, and applies tags and client/server attributes.
    """
    try:
        if span is None:
            return

        # 1. Reset and propagate tags
        reset_request_tags()
        try:
            inst = getattr(request, "institute", None)
            if inst and hasattr(inst, "subdomain") and inst.subdomain:
                sub = str(inst.subdomain)
                safe_set_attribute(span, "institute.subdomain", sub)
                safe_set_attribute(span, "institute", sub)
                ensure_request_tags({"institute.subdomain": sub, "institute": sub})
        except Exception:
            pass

        # 2. Context tokens & single pre-resolution
        try:
            cfg = _get_config()
        except Exception:
            cfg = None
        method = _request_method(request)
        path = getattr(request, "path", "/")

        preresolved_route, preresolved_view, _ = _resolve_request_route_and_view(request, path, method)
        route_to_publish = preresolved_route if (preresolved_route and preresolved_route != "__unmatched__") else None
        route_token = set_request_route(route_to_publish, method)
        view_token = set_request_view(preresolved_view)

        start_time = time.monotonic()
        request._tp_request_context = (route_token, view_token, start_time, preresolved_route)

        # 3. Prime request (request.trace_id, request.span_id, static tags)
        _prime_request(span, request)

        # 4. URL sanitization & query mode
        sanitized, target_url, url_path = _apply_sanitized_url_attributes(span, request, cfg=cfg, path=path)

        # 5. Set attributes
        safe_set_attribute(span, "span.type", "web")
        safe_set_attribute(span, "component", "django")
        safe_set_attribute(span, "normalized.service", "django")
        safe_set_attribute(span, "http.request.method", method)
        safe_set_attribute(span, "http.method", method)
        safe_set_attribute(span, "http.route", sanitized or target_url or url_path)
        safe_set_attribute(span, "url.scheme", getattr(request, "scheme", "http"))

        ua = ""
        if hasattr(request, "headers") and isinstance(request.headers, dict):
            ua = request.headers.get("user-agent", "")
        elif hasattr(request, "META") and isinstance(request.META, dict):
            ua = request.META.get("HTTP_USER_AGENT", "")
        if ua:
            safe_set_attribute(span, "user_agent.original", ua)
            safe_set_attribute(span, "http.user_agent", ua)

        if hasattr(request, "META") and isinstance(request.META, dict):
            from tp_trace.propagator import get_django_extraction_decision

            if get_django_extraction_decision() is False:
                tp = request.META.get("HTTP_TRACEPARENT") or request.META.get("traceparent")
                if tp:
                    safe_set_attribute(span, "http.client.traceparent", str(tp))

        if hasattr(request, "META") and isinstance(request.META, dict):
            trusted = cfg.trusted_proxies if cfg else []
            client_ip = _resolve_client_address(request, trusted)
            if client_ip:
                safe_set_attribute(span, "client.address", str(client_ip))
                safe_set_attribute(span, "http.client_ip", str(client_ip))
            remote_port = request.META.get("REMOTE_PORT")
            if remote_port:
                try:
                    safe_set_attribute(span, "client.port", int(remote_port))
                except Exception:
                    pass
            host = request.META.get("HTTP_HOST") or request.META.get("SERVER_NAME")
            if host:
                safe_set_attribute(span, "server.address", str(host).split(":")[0])
            server_proto = request.META.get("SERVER_PROTOCOL")
            if server_proto:
                safe_set_attribute(span, "network.protocol.version", str(server_proto))
                safe_set_attribute(span, "http.flavor", str(server_proto))

        if preresolved_route and preresolved_route != "__unmatched__":
            safe_set_attribute(span, "http.route_template", preresolved_route)
            start_span_name = f"{method} {preresolved_route}"
        else:
            start_span_name = f"{method} {path}"

        try:
            span.update_name(start_span_name)
        except Exception:
            pass
        safe_set_attribute(span, "resource.name", start_span_name)
        safe_set_attribute(span, "normalized.operation", start_span_name)
    except Exception:
        logger.debug("Error in django request hook", exc_info=True)


def _request_method(request: Any) -> str:
    """Normalize telemetry metadata without changing the request object."""
    method = getattr(request, "method", "GET")
    return method.upper() if isinstance(method, str) and method else "GET"


def _tp_trace_django_response_hook(span: Any, request: Any, response: Any) -> None:
    """Official OTel DjangoInstrumentor response hook.

    Finalizes normalized route, view name, status code, response headers
    (X-Trace-ID, X-Span-ID, traceparent), user attribution, request callback,
    and resets context tokens.
    """
    route_token = view_token = None
    try:
        ctx = getattr(request, "_tp_request_context", None)
        route_token = ctx[0] if ctx and len(ctx) > 0 else None
        view_token = ctx[1] if ctx and len(ctx) > 1 else None
        start_time = ctx[2] if ctx and len(ctx) > 2 else None
        preresolved_route = ctx[3] if ctx and len(ctx) > 3 else None

        if span is None:
            return

        try:
            cfg = _get_config()
        except Exception:
            cfg = None
        try:
            method = _request_method(request)
        except Exception:
            method = "GET"
        path = getattr(request, "path", "/")

        duration_ms = ((time.monotonic() - start_time) * 1000.0) if start_time else 0.0
        safe_set_attribute(span, "http.request.duration_ms", duration_ms)

        try:
            status_code = getattr(response, "status_code", 200)
        except Exception:
            status_code = 200
        try:
            status_code = int(status_code)
        except Exception:
            status_code = 200
        error = status_code >= 500

        try:
            norm_route, _, view_name = _resolve_request_route_and_view(request, path, method)
        except Exception:
            norm_route, view_name = "__unmatched__", "view"
        if not norm_route or norm_route == "__unmatched__":
            current_ctx_route = get_current_route()
            if current_ctx_route and current_ctx_route != "__unmatched__":
                norm_route = current_ctx_route
            elif preresolved_route and preresolved_route != "__unmatched__":
                norm_route = preresolved_route

        final_span_name = (
            f"{method} {status_code}" if (not norm_route or norm_route == "__unmatched__") else f"{method} {norm_route}"
        )
        final_route = str(status_code) if (not norm_route or norm_route == "__unmatched__") else norm_route
        try:
            span.update_name(final_span_name)
        except Exception:
            pass

        sanitized, target_url, url_path = _apply_sanitized_url_attributes(span, request, cfg=cfg, path=path)

        safe_set_attribute(span, "http.route", sanitized or target_url or url_path)
        safe_set_attribute(span, "http.route_template", final_route)

        if norm_route and norm_route != "__unmatched__":
            safe_set_attribute(span, "django.route", norm_route)
        safe_set_attribute(span, "http.response.status_code", status_code)
        safe_set_attribute(span, "http.status_code", status_code)
        safe_set_attribute(span, "django.view", str(view_name))
        safe_set_attribute(span, "django.view.name", str(view_name))
        safe_set_attribute(span, "resource.name", final_span_name)
        safe_set_attribute(span, "normalized.service", "django")
        safe_set_attribute(span, "normalized.operation", final_span_name)

        try:
            import http

            phrase = http.HTTPStatus(status_code).phrase
            safe_set_attribute(span, "http.status_text", phrase)
            safe_set_attribute(span, "http.response.status_text", phrase)
        except Exception:
            pass

        try:
            user = getattr(request, "user", None)
            if user is not None:
                try:
                    from django.utils.functional import SimpleLazyObject

                    if isinstance(user, SimpleLazyObject):
                        if hasattr(request, "_cached_user"):
                            user = request._cached_user
                        else:
                            user = None
                except Exception:
                    pass

                if user is not None:
                    is_auth = False
                    try:
                        is_auth_attr = getattr(user, "is_authenticated", False)
                        is_auth = is_auth_attr() if callable(is_auth_attr) else bool(is_auth_attr)
                    except Exception:
                        pass

                    if is_auth:
                        user_id = str(getattr(user, "pk", getattr(user, "id", "")))
                        if user_id:
                            safe_set_attribute(span, "usr.id", user_id)
                            safe_set_attribute(span, "user.id", user_id)
                            safe_set_attribute(span, "enduser.id", user_id)
                        safe_set_attribute(span, "user.is_authenticated", True)
        except Exception:
            pass
        _apply_request_callback(span, request, response)

        if error:
            safe_set_attribute(span, "error", True)
            safe_set_attribute(span, "error.type", str(status_code))
            safe_set_status(span, StatusCode.ERROR, description=f"HTTP {status_code}")
        else:
            safe_set_attribute(span, "error", False)
            safe_set_status(span, StatusCode.OK)

        try:
            span_ctx = span.get_span_context()
        except Exception:
            span_ctx = None
        if span_ctx is not None and (hasattr(response, "headers") or hasattr(response, "__setitem__")):
            trace_id_hex = _format_trace_id(span_ctx.trace_id)
            span_id_hex = _format_span_id(span_ctx.span_id)
            try:
                response["X-Trace-ID"] = trace_id_hex
                response["X-Span-ID"] = span_id_hex
                trace_flags = f"{span_ctx.trace_flags:02x}"
                response["traceparent"] = f"00-{trace_id_hex}-{span_id_hex}-{trace_flags}"
            except Exception:
                pass
    except Exception:
        logger.debug("Error in django response hook", exc_info=True)
    finally:
        if span is not None:
            try:
                tags = current_tags.get()
                if tags:
                    for key, value in tags.items():
                        if value is not None:
                            safe_set_attribute(span, "tp_trace.metric." + str(key), str(value))
            except Exception:
                pass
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
