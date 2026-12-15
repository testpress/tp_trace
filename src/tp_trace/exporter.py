"""Fail-safe span exporter wrapper for tp_trace.

Guarantees that telemetry export failures (network errors, connection refused,
unreachable collectors, DNS failures, timeouts) NEVER crash or disrupt the host application.
"""

import logging
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple
from opentelemetry.context import attach, detach, set_value
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace import SpanKind

try:
    from opentelemetry.sdk.trace.export import _BSP_RESET_ONCE  # type: ignore[attr-defined]
except ImportError:
    _BSP_RESET_ONCE = None  # type: ignore

try:
    from opentelemetry.sdk.trace.export import _SUPPRESS_INSTRUMENTATION_KEY
except ImportError:
    _SUPPRESS_INSTRUMENTATION_KEY = "suppress_instrumentation"

from tp_trace.normalize import normalize_span_attributes, resolve_span_service_name

logger = logging.getLogger("tp_trace.exporter")

_RESOURCE_CACHE_MAX_SIZE = 128
_RESOURCE_CACHE: Dict[Tuple[int, str], Tuple[Resource, Resource]] = {}
_RESOURCE_CACHE_LOCK = threading.Lock()
_LOGGED_MISSING_RESOURCE_ATTR = False


def _get_derived_resource(res: Resource, target_name: str) -> Resource:
    """Return a cached Resource with service.name set to target_name."""
    cache_key = (id(res), target_name)
    with _RESOURCE_CACHE_LOCK:
        entry = _RESOURCE_CACHE.get(cache_key)
        if entry is not None and entry[0] is res:
            return entry[1]

    res_attrs = getattr(res, "attributes", None) or {}
    new_attrs = dict(res_attrs)
    new_attrs["service.name"] = target_name
    schema_url: Optional[str] = getattr(res, "schema_url", None)
    derived = Resource(new_attrs, schema_url)

    with _RESOURCE_CACHE_LOCK:
        entry = _RESOURCE_CACHE.get(cache_key)
        if entry is not None and entry[0] is res:
            return entry[1]
        if len(_RESOURCE_CACHE) >= _RESOURCE_CACHE_MAX_SIZE:
            _RESOURCE_CACHE.clear()
        _RESOURCE_CACHE[cache_key] = (res, derived)
    return derived


def _apply_span_service_name(span: Any) -> None:
    """Attach a category-specific service.name Resource to the span for waterfall coloring."""
    global _LOGGED_MISSING_RESOURCE_ATTR
    res = getattr(span, "resource", None)
    if res is None:
        return
    if not hasattr(span, "_resource"):
        if not _LOGGED_MISSING_RESOURCE_ATTR:
            _LOGGED_MISSING_RESOURCE_ATTR = True
            logger.debug("tp_trace: Span lacks _resource; skipping per-span service.name override.")
        return
    res_attrs = getattr(res, "attributes", None) or {}
    base_name = str(res_attrs.get("service.name") or "")
    if not base_name:
        return
    target_name = resolve_span_service_name(span, base_name)
    if target_name == base_name:
        return
    span._resource = _get_derived_resource(res, target_name)


def _ensure_normalized_attributes(span: Any) -> None:
    try:
        normalize_span_attributes(span)
        _apply_span_service_name(span)
    except Exception:
        pass


def _is_unsampled_internal_span(span: ReadableSpan) -> bool:
    """Return True for SpanKind.INTERNAL spans in metrics-only (RECORD_ONLY) traces."""
    try:
        if span.kind != SpanKind.INTERNAL:
            return False

        ctx = span.get_span_context()
        return ctx is not None and not bool(ctx.trace_flags.sampled)
    except Exception:
        return False


class SafeSpanExporter(SpanExporter):
    """Fail-safe wrapper around any OpenTelemetry SpanExporter.

    If the collector is down, unreachable, or refusing connections (e.g. Errno 61),
    this wrapper absorbs the error, logs a rate-limited diagnostic warning, and returns
    SpanExportResult.FAILURE without allowing any exception to bubble up.
    """

    def __init__(self, exporter: SpanExporter, endpoint: Optional[str] = None):
        self._exporter = exporter
        self._endpoint = endpoint or getattr(exporter, "_endpoint", "collector")
        self._last_log_time = -float("inf")
        self._error_count = 0

    def export(self, spans: Any) -> SpanExportResult:
        try:
            if hasattr(spans, "__iter__"):
                for s in spans:
                    _ensure_normalized_attributes(s)
            res = self._exporter.export(spans)
            if res == SpanExportResult.SUCCESS and self._error_count > 0:
                logger.info("tp_trace: Connection to collector at %s restored.", self._endpoint)
                self._error_count = 0
            return res
        except Exception as exc:
            self._error_count += 1
            now = time.monotonic()
            # Rate-limit warnings: log first failure, then at most once every 5 minutes
            if now - self._last_log_time > 300:
                self._last_log_time = now
                logger.warning(
                    "tp_trace: Unable to export spans to collector at %s (%s). "
                    "Host application is completely unaffected. (Failures: %d)",
                    self._endpoint,
                    exc,
                    self._error_count,
                )
            return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        try:
            self._exporter.shutdown()
        except Exception:
            pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        try:
            return self._exporter.force_flush(timeout_millis)
        except Exception:
            return False


def batch_export_options(
    schedule_delay_millis: Optional[int] = None,
    max_export_batch_size: Optional[int] = None,
) -> Dict[str, int]:
    """Keep bounded defaults while honoring standard OTel queue tuning knobs."""
    overrides: Dict[str, Optional[int]] = {
        "max_export_batch_size": max_export_batch_size,
        "schedule_delay_millis": schedule_delay_millis,
    }
    options = {}
    for key, env, default in (
        ("max_queue_size", "OTEL_BSP_MAX_QUEUE_SIZE", 2048),
        ("max_export_batch_size", "OTEL_BSP_MAX_EXPORT_BATCH_SIZE", 256),
        ("schedule_delay_millis", "OTEL_BSP_SCHEDULE_DELAY", 1000),
    ):
        override = overrides.get(key)
        raw_value: Any = override if override is not None else os.environ.get(env, default)
        try:
            if isinstance(raw_value, bool):
                raise ValueError("must be positive")
            value = int(raw_value)
            if value <= 0:
                raise ValueError("must be positive")
        except (TypeError, ValueError):
            source = key if override is not None else env
            logger.warning("tp_trace: Invalid %s; using %s", source, default)
            value = default
        options[key] = value
    options["max_export_batch_size"] = min(options["max_export_batch_size"], options["max_queue_size"])
    return options


class AllSpansBatchSpanProcessor(BatchSpanProcessor):
    """BatchSpanProcessor that emits sampled spans and non-INTERNAL RECORD_ONLY spans.

    Standard BatchSpanProcessor drops spans where not (span.context and span.context.trace_flags.sampled).
    To support sampling-independent RED metrics in the OpenTelemetry Collector via spanmetrics,
    this processor forwards sampled spans and non-INTERNAL RECORD_ONLY unsampled spans.
    Unsampled SpanKind.INTERNAL spans are skipped before entering the export queue because
    spanmetrics drops internal spans anyway. The Collector aggregates exported spans into golden
    signals and statelessly drops unsampled spans before exporting traces to Tempo.
    """

    def _warn_queue_failure(self, reason: Any) -> None:
        if not getattr(self, "_queue_failure_warned", False):
            self._queue_failure_warned = True
            logger.warning(
                "tp_trace: Unable to queue all recording spans (%s); RED metrics may undercount. "
                "Check Collector availability, export throughput, and SDK compatibility.",
                reason,
            )

    def _restart_legacy_worker_after_fork(self) -> None:
        """Rebuild known deque-worker state if the SDK has no reset hook.

        Reusing an inherited Condition can deadlock the child; its parent's
        worker thread also does not survive fork. Unknown layouts fail safely
        through on_end's warning rather than touching inherited locks.
        """
        queue: Any = getattr(self, "queue", None)
        worker = getattr(self, "worker", None)
        if not hasattr(queue, "appendleft") or not callable(worker):
            raise RuntimeError("Unsupported legacy batch worker after fork")
        self.condition = threading.Condition(threading.Lock())
        queue.clear()
        self.worker_thread = threading.Thread(name="OtelBatchSpanProcessor", target=worker, daemon=True)
        self._pid = os.getpid()
        self.worker_thread.start()

    def on_end(self, span: ReadableSpan) -> None:
        # Both compatibility paths are fail-safe: processor failures must not
        # escape span.end() into application code.
        try:
            if getattr(self, "done", False):
                return
            if _is_unsampled_internal_span(span):
                return
            if hasattr(self, "_batch_processor"):
                self._batch_processor.emit(span)
                return

            # OTel SDK 1.20–1.33: isolate private deque/fork integration here.
            if hasattr(self, "_pid") and self._pid != os.getpid():
                reset = getattr(self, "_at_fork_reinit", None)
                if reset is None:
                    self._restart_legacy_worker_after_fork()
                elif _BSP_RESET_ONCE is not None:
                    _BSP_RESET_ONCE.do_once(reset)
                else:
                    reset()

            q: Any = getattr(self, "queue", None)
            if hasattr(q, "appendleft"):
                if len(q) == getattr(self, "max_queue_size"):
                    self._spans_dropped = True
                    self._warn_queue_failure("bounded export queue is full")
                q.appendleft(span)
                if hasattr(self, "condition") and len(q) >= getattr(self, "max_export_batch_size"):
                    with self.condition:
                        self.condition.notify()
            elif hasattr(q, "put_nowait"):
                q.put_nowait(span)
            else:
                # Upstream on_end silently rejects RECORD_ONLY spans. Do not
                # pretend that fallback preserves full-population metrics.
                self._warn_queue_failure("unsupported OpenTelemetry batch queue")
        except Exception as exc:
            self._warn_queue_failure(type(exc).__name__)


class AllSpansSimpleSpanProcessor(SimpleSpanProcessor):
    """SimpleSpanProcessor that exports sampled spans and non-INTERNAL RECORD_ONLY spans synchronously."""

    def on_end(self, span: ReadableSpan) -> None:
        if getattr(self, "_shutdown", False):
            return
        if _is_unsampled_internal_span(span):
            return
        token = attach(set_value(_SUPPRESS_INSTRUMENTATION_KEY, True))
        try:
            self.span_exporter.export((span,))
        except Exception as exc:
            logger.debug("tp_trace: Exception while exporting span: %s", exc)
        finally:
            if hasattr(self, "_metrics") and hasattr(self._metrics, "finish_items"):
                try:
                    finish_fn = getattr(self._metrics, "finish_items")
                    finish_fn(1)
                except Exception:
                    pass
            detach(token)



try:
    from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult
except ImportError:
    MetricExporter = object  # type: ignore
    MetricExportResult = None  # type: ignore


class SafeMetricExporter(MetricExporter):
    """Fail-safe wrapper around any OpenTelemetry MetricExporter.

    If the collector is down or unreachable, absorbs errors, logs rate-limited
    diagnostic warnings, and returns MetricExportResult.FAILURE without breaking
    the application.
    """

    def __init__(self, exporter: Any, endpoint: Optional[str] = None):
        pref_temp = getattr(exporter, "_preferred_temporality", None)
        pref_agg = getattr(exporter, "_preferred_aggregation", None)
        try:
            super().__init__(preferred_temporality=pref_temp, preferred_aggregation=pref_agg)
        except Exception:
            pass
        self._exporter = exporter
        self._endpoint = endpoint or getattr(exporter, "_endpoint", "collector")
        self._last_log_time = -float("inf")
        self._error_count = 0

    @property
    def _preferred_temporality(self) -> Any:  # type: ignore[override]
        return getattr(self._exporter, "_preferred_temporality", {})

    @property
    def _preferred_aggregation(self) -> Any:  # type: ignore[override]
        return getattr(self._exporter, "_preferred_aggregation", {})

    def export(self, metrics_data: Any, timeout_millis: float = 10000, **kwargs: Any) -> Any:
        try:
            res = self._exporter.export(metrics_data, timeout_millis=timeout_millis, **kwargs)
            if MetricExportResult is not None and res == MetricExportResult.SUCCESS and self._error_count > 0:
                logger.info("tp_trace: Connection to collector metrics at %s restored.", self._endpoint)
                self._error_count = 0
            return res
        except Exception as exc:
            self._error_count += 1
            now = time.monotonic()
            if now - self._last_log_time > 300:
                self._last_log_time = now
                logger.warning(
                    "tp_trace: Unable to export metrics to collector at %s (%s). "
                    "Host application is completely unaffected. (Failures: %d)",
                    self._endpoint,
                    exc,
                    self._error_count,
                )
            if MetricExportResult is not None:
                return MetricExportResult.FAILURE
            return None

    def shutdown(self, timeout_millis: float = 30000, **kwargs: Any) -> None:
        try:
            self._exporter.shutdown(timeout_millis=timeout_millis, **kwargs)
        except Exception:
            pass

    def force_flush(self, timeout_millis: float = 30000) -> bool:
        try:
            return bool(self._exporter.force_flush(timeout_millis=timeout_millis))
        except Exception:
            return False
