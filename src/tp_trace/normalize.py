"""Shared span attribute normalization for tp_trace.

Consolidates normalization that was duplicated between RouteEnrichingSpanProcessor
and SafeSpanExporter. Uses public API when possible, falls back to compat shim
only for ended spans with third-party instrumentors.
"""

from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from opentelemetry.trace import SpanKind

from tp_trace.compat.attributes import (
    delete_attribute_safe,
    get_attributes_view,
    get_mutable_attributes,
    set_attribute_safe,
)


def _set_attr(span: Any, key: str, value: Any) -> None:
    try:
        set_attribute_safe(span, key, value)
    except Exception:
        pass


def _infer_operation(span: Any, attrs: Dict[str, Any], svc: Optional[str]) -> Optional[str]:
    db_system = attrs.get("db.system") or attrs.get("db.system.name")
    if svc == "redis" or db_system == "redis":
        if attrs.get("db.redis.pipeline_length") is not None and attrs.get("db.redis.pipeline_length") != 0:
            return "redis.pipeline"
        if attrs.get("db.operation"):
            return f"redis.{str(attrs.get('db.operation')).lower()}"
        name = getattr(span, "name", "") or ""
        raw = str(name).replace("🔸", "").replace("REDIS:", "").replace("redis:", "").strip().lower()
        return f"redis.{raw}" if raw else "redis.command"
    elif svc in ("postgres", "pgbouncer") or db_system in ("postgres", "postgresql"):
        return "db.query"
    elif svc == "django":
        route_val = attrs.get("http.route_template") or attrs.get("http.route")
        method = attrs.get("http.method")
        if method and route_val:
            return f"{method} {route_val}"
        return getattr(span, "name", "")
    elif attrs.get("rpc.service") and attrs.get("rpc.method"):
        return f"{attrs.get('rpc.service')}.{attrs.get('rpc.method')}"
    elif db_system or attrs.get("db.statement") or attrs.get("db.query.text"):
        return attrs.get("db.operation") or attrs.get("db.operation.name") or "db.query"
    elif attrs.get("http.method") and (attrs.get("http.route_template") or attrs.get("http.route")):
        route_val = attrs.get("http.route_template") or attrs.get("http.route")
        return f"{attrs.get('http.method')} {route_val}"
    else:
        return getattr(span, "name", "")


def preserve_sampled_attribute(span: Any) -> None:
    """Protect tp_trace.sampled through export against BoundedAttributes eviction."""
    try:
        ctx = getattr(span, "context", None)
        if ctx is None and hasattr(span, "get_span_context"):
            try:
                ctx = span.get_span_context()
            except Exception:
                ctx = None
        trace_flags = getattr(ctx, "trace_flags", None)
        if trace_flags is not None:
            sampled_decision = bool(getattr(trace_flags, "sampled", False))
            target = get_mutable_attributes(span)
            if target is not None:
                target["tp_trace.sampled"] = sampled_decision
            else:
                _set_attr(span, "tp_trace.sampled", sampled_decision)
    except Exception:
        pass


def normalize_span_attributes(span: Any) -> None:
    """Normalize span attributes for tp_trace RED metrics/export."""
    try:
        preserve_sampled_attribute(span)

        target = get_mutable_attributes(span)
        attrs = get_attributes_view(span)

        # Owned Celery
        is_owned_celery = bool(attrs.get("tp_trace.celery.owned")) or bool(
            target and target.get("tp_trace.celery.owned")
        )
        if is_owned_celery:
            for bad_key in (
                "http.method",
                "http.request.method",
                "http.route",
                "http.route_template",
                "django.route",
            ):
                delete_attribute_safe(span, bad_key)
            if not attrs.get("normalized.service"):
                _set_attr(span, "normalized.service", "celery")
            if not attrs.get("normalized.operation"):
                kind = getattr(span, "kind", None)
                action = "apply_async" if kind == SpanKind.PRODUCER else "run"
                _set_attr(span, "normalized.operation", f"celery.{action}.unknown")
            return

        # Strip http attrs from DB/cache
        db_system = attrs.get("db.system") or attrs.get("db.system.name")
        svc_cand = attrs.get("normalized.service") or db_system or ""
        if db_system or svc_cand in ("redis", "postgres", "pgbouncer"):
            for bad_key in ("http.method", "http.request.method", "http.route"):
                delete_attribute_safe(span, bad_key)

        # Normalize service
        if not attrs.get("normalized.service"):
            svc = (
                attrs.get("peer.service") or db_system or attrs.get("rpc.system") or attrs.get("component")
            )
            if svc == "postgresql":
                svc = "postgres"
            elif svc == "aws-api":
                svc = "aws-s3"
            _set_attr(span, "normalized.service", str(svc or "django"))

        svc = attrs.get("normalized.service") or (target.get("normalized.service") if target else None)

        # Normalize operation
        if not attrs.get("normalized.operation"):
            op = _infer_operation(span, attrs, svc)
            if op:
                _set_attr(span, "normalized.operation", str(op))
    except Exception:
        pass


_ATTR_NORMALIZED_SERVICE = "normalized.service"
_ATTR_DB_INSTANCE = "db.instance"
_ATTR_DB_CONNECTION_ALIAS = "db.connection_alias"
_ATTR_DB_ROLE = "db.role"
_DB_ROLE_REPLICA = "replica"
_POSTGRES_SERVICES = frozenset({"postgres", "postgresql"})
_SERVICE_POSTGRES_DEFAULT = "postgres-default"
_SERVICE_POSTGRES_REPLICA = "postgres-replica"
_SERVICE_AWS = "aws"
_AWS_PREFIX = "aws"

_SERVICE_CATEGORY_MAP: Dict[str, str] = {
    "pgbouncer": "pgbouncer",
    "redis": "redis",
    "celery": "celery",
    "requests": "http",
    "boto": _SERVICE_AWS,
}


def _get_normalized_attr(attrs: Mapping[str, Any], key: str) -> str:
    """Return a stripped, lowercase string attribute, or empty string if missing."""
    return str(attrs.get(key) or "").strip().lower()


def _postgres_service_name(attrs: Mapping[str, Any]) -> str:
    """Return the PostgreSQL service name from the DB alias (e.g. postgres-default, postgres-slave1)."""
    alias = _get_normalized_attr(attrs, _ATTR_DB_INSTANCE) or _get_normalized_attr(
        attrs, _ATTR_DB_CONNECTION_ALIAS
    )
    if alias:
        return f"postgres-{alias}"
    if _get_normalized_attr(attrs, _ATTR_DB_ROLE) == _DB_ROLE_REPLICA:
        return _SERVICE_POSTGRES_REPLICA
    return _SERVICE_POSTGRES_DEFAULT


_CategoryMatcher = Callable[[str], bool]
_CategoryResolver = Callable[[Mapping[str, Any]], str]

_DYNAMIC_CATEGORY_RULES: Tuple[Tuple[_CategoryMatcher, _CategoryResolver], ...] = (
    (lambda svc: svc in _POSTGRES_SERVICES, _postgres_service_name),
    (lambda svc: svc.startswith(_AWS_PREFIX), lambda _attrs: _SERVICE_AWS),
)


def _resolve_category(norm_svc: str, attrs: Mapping[str, Any]) -> Optional[str]:
    """Resolve the layer service name from static mappings or dynamic rules."""
    if norm_svc in _SERVICE_CATEGORY_MAP:
        return _SERVICE_CATEGORY_MAP[norm_svc]
    for matches, resolver in _DYNAMIC_CATEGORY_RULES:
        if matches(norm_svc):
            return resolver(attrs)
    return None


def resolve_span_service_name(span: Any, base_service_name: str) -> str:
    """Resolve a category-specific service.name for waterfall coloring.

    Keeps base_service_name (e.g. testpress, tpstreams) for Django/root and
    uncategorized spans, while mapping dependency spans (postgres-default,
    postgres-slave1, pgbouncer, redis, celery, http, aws) to distinct service
    names so Grafana colors each layer differently.
    """
    if not base_service_name:
        return base_service_name
    attrs: Mapping[str, Any] = getattr(span, "attributes", None) or {}
    norm_svc = _get_normalized_attr(attrs, _ATTR_NORMALIZED_SERVICE)
    if not norm_svc:
        return base_service_name
    category = _resolve_category(norm_svc, attrs)
    if not category:
        return base_service_name
    return category
