"""Metrics recorder for tp_trace.

Manages N+1 anomaly detection metrics and cardinality diagnostics.
RED metrics (calls_total, duration_milliseconds) are now aggregated by the
OpenTelemetry Collector's spanmetrics connector from 100% of finished spans,
eliminating per-worker metric streams and in-process histogram overhead.
"""

import logging
import os
import socket
import threading
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from opentelemetry.metrics import Counter, Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader
from opentelemetry.sdk.metrics.view import View
from opentelemetry.sdk.resources import Resource

from tp_trace.config import SDKConfig

logger = logging.getLogger("tp_trace.metrics")

# Retained for backward compatibility only; no longer used for in-SDK recording.
# RED metrics (calls_total, duration_milliseconds) are now aggregated by the
# OpenTelemetry Collector spanmetrics connector from 100% of finished spans.
LATENCY_BUCKETS_MS: List[float] = [
    5.0,
    25.0,
    100.0,
    250.0,
    500.0,
    1000.0,
    2500.0,
    5000.0,
]

_PROCESS_IDENTITY: Optional[Tuple[int, str, str]] = None
_HOSTNAME: Optional[str] = None


def _get_hostname() -> str:
    global _HOSTNAME
    if _HOSTNAME is None:
        try:
            _HOSTNAME = socket.gethostname() or "localhost"
        except Exception:
            _HOSTNAME = "localhost"
    return _HOSTNAME


def get_process_worker_identity(prefix: Optional[str] = None) -> str:
    """Return a process identity bounded to PID space and resolved prefix.

    Lock-free memo keyed by (pid, prefix) that derives fork safety by checking
    os.getpid() on invocation. Multiple services or recorders with different
    prefixes in the same process do not clash.
    """
    global _PROCESS_IDENTITY
    current_pid = os.getpid()
    resolved_prefix = (
        prefix
        or os.environ.get("TP_TRACE_SERVICE_INSTANCE_ID")
        or os.environ.get("OTEL_SERVICE_INSTANCE_ID")
        or _get_hostname()
    )
    cached = _PROCESS_IDENTITY
    if cached is not None and cached[0] == current_pid and cached[1] == resolved_prefix:
        return cached[2]

    identity = f"{resolved_prefix}:{current_pid}"
    _PROCESS_IDENTITY = (current_pid, resolved_prefix, identity)
    return identity


_ACTIVE_RECORDER: Optional["RedMetricsRecorder"] = None


class RedMetricsRecorder:
    """Records custom N+1 and cardinality diagnostic metrics."""

    def __init__(
        self,
        meter_provider: MeterProvider,
        config: Optional[SDKConfig] = None,
        readers: Optional[List[MetricReader]] = None,
    ) -> None:
        self.meter_provider = meter_provider
        self.config = config
        self.worker_id_prefix: str = (
            config.service_instance_id
            if (config and config.service_instance_id)
            else (
                os.environ.get("TP_TRACE_SERVICE_INSTANCE_ID")
                or os.environ.get("OTEL_SERVICE_INSTANCE_ID")
                or _get_hostname()
            )
        )
        self._cached_identity: Optional[Tuple[int, str]] = None
        self.readers: List[MetricReader] = readers or []
        self.meter = meter_provider.get_meter("tp_trace")
        self.metric_cardinality_limit = max(1, int(getattr(config, "metric_cardinality_limit", 5000))) if config else 5000
        self._metric_series_lock = threading.RLock()
        self._repeated_query_series: Set[Tuple[Tuple[str, str], ...]] = set()
        self._repeated_query_owners: Set[Tuple[str, str]] = set()
        self._breakdown_series: Set[Tuple[Tuple[str, str], ...]] = set()
        self._breakdown_owners: Set[Tuple[str, str]] = set()
        self._admitted_diagnostic_services: Set[str] = set()

        # Instrument contracts for N+1 anomaly detection and cardinality diagnostics:
        self.repeated_query_affected_requests_total: Counter = self.meter.create_counter(
            name="apm_repeated_query_affected_requests_total",
            description="Total HTTP requests affected by detected repeated query (potential N+1) patterns",
            unit="1",
        )
        self.cardinality_grouping_total: Counter = self.meter.create_counter(
            name="apm_cardinality_grouping_total",
            description="Total observations grouped into __other__ due to cardinality limits",
            unit="1",
        )
        # Keep unit="1" because "_milliseconds_total" is already in the name;
        # Prometheus exporters would otherwise double-suffix "_milliseconds".
        self.request_time_breakdown_ms: Counter = self.meter.create_counter(
            name="apm_request_time_breakdown_milliseconds_total",
            description="Exact per-request time breakdown across Django and downstream dependencies in milliseconds",
            unit="1",
        )
        self.request_time_breakdown_dropped_total: Counter = self.meter.create_counter(
            name="apm_request_time_breakdown_dropped_total",
            description="Total client intervals or span-parent links dropped by RequestBreakdownSpanProcessor",
            unit="1",
        )
        try:
            self.cardinality_tracked_gauge = self.meter.create_observable_gauge(
                name="apm_cardinality_tracked",
                callbacks=[self._observe_cardinality_tracked],
                description="Current count of tracked entities under cardinality limits",
                unit="",
            )
            self.cardinality_limit_gauge = self.meter.create_observable_gauge(
                name="apm_cardinality_limit",
                callbacks=[self._observe_cardinality_limit],
                description="Configured cardinality limit by scope and service",
                unit="",
            )
        except Exception as exc:
            logger.debug("Failed to create cardinality observable gauges: %s", exc)

    def shutdown(self) -> None:
        """Shut down metric readers and meter provider."""
        try:
            for r in self.readers:
                try:
                    r.shutdown()
                except Exception:
                    pass
            self.meter_provider.shutdown()
        except Exception:
            pass

    def _observe_cardinality_tracked(self, options: Any = None) -> Iterable[Observation]:
        try:
            cfg = self.config
            resolved_project = str((cfg.project_name if cfg else None) or "default")
            resolved_cluster = str((cfg.cluster_name if cfg else None) or "")
            current_pid = os.getpid()
            cached_ident = self._cached_identity
            if cached_ident is not None and cached_ident[0] == current_pid:
                worker_identity = cached_ident[1]
            else:
                worker_identity = get_process_worker_identity(prefix=self.worker_id_prefix)
                self._cached_identity = (current_pid, worker_identity)

            # Metric series tracked
            with self._metric_series_lock:
                series_count = len(self._repeated_query_series)
            yield Observation(
                series_count,
                {
                    "project_name": resolved_project,
                    "cluster_name": resolved_cluster,
                    "normalized_service": "all",
                    "scope": "metric_series",
                    "worker_id": worker_identity,
                    "metric_source": "tp_trace_sdk",
                },
            )
        except Exception as exc:
            logger.debug("Failed to observe cardinality tracked: %s", exc)

    def _observe_cardinality_limit(self, options: Any = None) -> Iterable[Observation]:
        try:
            cfg = self.config
            resolved_project = str((cfg.project_name if cfg else None) or "default")
            resolved_cluster = str((cfg.cluster_name if cfg else None) or "")
            current_pid = os.getpid()
            cached_ident = self._cached_identity
            if cached_ident is not None and cached_ident[0] == current_pid:
                worker_identity = cached_ident[1]
            else:
                worker_identity = get_process_worker_identity(prefix=self.worker_id_prefix)
                self._cached_identity = (current_pid, worker_identity)

            yield Observation(
                self.metric_cardinality_limit,
                {
                    "project_name": resolved_project,
                    "cluster_name": resolved_cluster,
                    "normalized_service": "all",
                    "scope": "metric_series",
                    "worker_id": worker_identity,
                    "metric_source": "tp_trace_sdk",
                },
            )
        except Exception as exc:
            logger.debug("Failed to observe cardinality limit: %s", exc)

    def record_cardinality_grouping(
        self,
        *,
        service: str,
        scope: str,
        cause: str,
        project_name: Optional[str] = None,
        cluster_name: Optional[str] = None,
    ) -> None:
        """Record diagnostic count of an observation grouped into __other__."""
        try:
            cfg = self.config
            resolved_project = str(project_name or (cfg.project_name if cfg else None) or "default")
            resolved_cluster = str(cluster_name or (cfg.cluster_name if cfg else None) or "")

            current_pid = os.getpid()
            cached_ident = self._cached_identity
            if cached_ident is not None and cached_ident[0] == current_pid:
                worker_identity = cached_ident[1]
            else:
                worker_identity = get_process_worker_identity(prefix=self.worker_id_prefix)
                self._cached_identity = (current_pid, worker_identity)

            valid_scopes = {"operation", "route", "service", "metric_series", "repeated_queries", "request_breakdown"}
            valid_causes = {
                "operation_limit",
                "route_limit",
                "service_limit",
                "metric_series_limit",
                "repeated_query_series_limit",
                "request_breakdown_series_limit",
            }
            norm_scope = scope if scope in valid_scopes else "unknown"
            norm_cause = cause if cause in valid_causes else "unknown"

            with self._metric_series_lock:
                if len(self._admitted_diagnostic_services) < 64:
                    self._admitted_diagnostic_services.add(str(service))
                    norm_service = str(service)
                elif str(service) in self._admitted_diagnostic_services:
                    norm_service = str(service)
                else:
                    norm_service = "__other__"

            attributes = {
                "project_name": resolved_project,
                "cluster_name": resolved_cluster,
                "normalized_service": norm_service,
                "scope": norm_scope,
                "cause": norm_cause,
                "worker_id": worker_identity,
                "metric_source": "tp_trace_sdk",
            }
            self.cardinality_grouping_total.add(1, attributes)
        except Exception as exc:
            logger.debug("Failed to record cardinality grouping diagnostic: %s", exc)

    def record_request_time_breakdown(
        self,
        *,
        breakdown: Dict[Tuple[str, str, str], float],
        project_name: Optional[str] = None,
        cluster_name: Optional[str] = None,
    ) -> None:
        """Record exact per-request time breakdown milliseconds per component."""
        try:
            if not breakdown:
                return
            cfg = self.config
            resolved_project = str(project_name or (cfg.project_name if cfg else None) or "default")
            resolved_cluster = str(cluster_name or (cfg.cluster_name if cfg else None) or "")

            current_pid = os.getpid()
            cached_ident = self._cached_identity
            if cached_ident is not None and cached_ident[0] == current_pid:
                worker_identity = cached_ident[1]
            else:
                worker_identity = get_process_worker_identity(prefix=self.worker_id_prefix)
                self._cached_identity = (current_pid, worker_identity)

            owner = (resolved_project, resolved_cluster)
            for (norm_service, db_instance, db_pool), duration_ms in breakdown.items():
                if duration_ms <= 0:
                    continue
                svc = str(norm_service or "django")
                inst = str(db_instance or "")
                dependency = f"{svc} / {inst}" if inst else svc
                attributes: Dict[str, Any] = {
                    "project_name": resolved_project,
                    "cluster_name": resolved_cluster,
                    "normalized_service": svc,
                    "db_instance": inst,
                    "db_connection_pool": str(db_pool or ""),
                    "dependency": dependency,
                    "worker_id": worker_identity,
                    "metric_source": "tp_trace_sdk",
                }
                key = tuple(sorted((str(k), str(v)) for k, v in attributes.items()))
                is_core_django = svc == "django" and not inst and not db_pool
                with self._metric_series_lock:
                    if key not in self._breakdown_series:
                        if is_core_django or len(self._breakdown_series) < self.metric_cardinality_limit:
                            self._breakdown_series.add(key)
                            self._breakdown_owners.add(owner)
                        else:
                            overflow_owner = owner if owner in self._breakdown_owners else ("__other__", "__other__")
                            self.record_cardinality_grouping(
                                service=svc,
                                scope="request_breakdown",
                                cause="request_breakdown_series_limit",
                                project_name=overflow_owner[0],
                                cluster_name=overflow_owner[1],
                            )
                            attributes = {
                                "project_name": overflow_owner[0],
                                "cluster_name": overflow_owner[1],
                                "normalized_service": "__other__",
                                "db_instance": "",
                                "db_connection_pool": "",
                                "dependency": "__other__",
                                "worker_id": worker_identity,
                                "metric_source": "tp_trace_sdk",
                            }
                self.request_time_breakdown_ms.add(float(duration_ms), attributes)
        except Exception as exc:
            logger.debug("Failed to record request time breakdown: %s", exc)

    def record_request_time_breakdown_dropped(
        self,
        *,
        reason: str,
        count: int = 1,
        normalized_service: Optional[str] = None,
        project_name: Optional[str] = None,
        cluster_name: Optional[str] = None,
    ) -> None:
        """Record dropped breakdown intervals or evicted span-parent links."""
        try:
            if count <= 0:
                return
            cfg = self.config
            resolved_project = str(project_name or (cfg.project_name if cfg else None) or "default")
            resolved_cluster = str(cluster_name or (cfg.cluster_name if cfg else None) or "")
            attributes: Dict[str, Any] = {
                "project_name": resolved_project,
                "cluster_name": resolved_cluster,
                "normalized_service": str(normalized_service or "django"),
                "reason": str(reason or "unknown"),
                "metric_source": "tp_trace_sdk",
            }
            self.request_time_breakdown_dropped_total.add(int(count), attributes)
        except Exception as exc:
            logger.debug("Failed to record dropped breakdown count: %s", exc)

    def record_request(
        self,
        *,
        method: str,
        route: str,
        status_code: int,
        error: bool,
        duration_ms: float,
        service: str = "django",
        operation: Optional[str] = None,
        project_name: Optional[str] = None,
        cluster_name: Optional[str] = None,
        extra_attributes: Optional[Dict[str, Any]] = None,
    ) -> None:
        """No-op: RED metrics are now aggregated by the Collector spanmetrics connector.

        Retained for backward compatibility so callers do not need changes.
        """

    def record_dependency_span(
        self,
        *,
        service: str,
        operation: str,
        duration_ms: float,
        error: bool = False,
        span_kind: str = "SPAN_KIND_CLIENT",
        route: Optional[str] = None,
        db_instance: Optional[str] = None,
        db_system: Optional[str] = None,
        http_method: Optional[str] = None,
        status_code: Optional[Any] = None,
        project_name: Optional[str] = None,
        cluster_name: Optional[str] = None,
        subdomain: Optional[str] = None,
        extra_attributes: Optional[Dict[str, Any]] = None,
    ) -> None:
        """No-op: RED metrics are now aggregated by the Collector spanmetrics connector.

        Retained for backward compatibility so callers do not need changes.
        """

    def record_repeated_query_affected_request(
        self,
        *,
        method: str,
        route: str,
        service: str = "django",
        project_name: Optional[str] = None,
        cluster_name: Optional[str] = None,
        extra_attributes: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Record one request affected by a repeated-query candidate.

        Fail-safe: Any error during recording is safely absorbed and never disrupts
        the host application.
        Strict low-cardinality label allowlist: normalized service, http.route, http.method,
        project_name, cluster_name, metric_source, and worker_id. Request tags,
        including institute, remain trace attributes and never split metric series.
        Never emits raw SQL, query text, or trace IDs. ``worker_id`` keeps independent
        process counters from being merged into one reset-prone stream by the Collector.
        The configured cardinality limit admits detailed series independently
        of RED metrics. Excess combinations share one overflow series per
        admitted project/cluster and one shared series for new owners.
        """
        try:
            cfg = self.config
            resolved_project = project_name or (cfg.project_name if cfg else None) or "default"
            resolved_cluster = cluster_name or (cfg.cluster_name if cfg else None) or ""

            attributes: Dict[str, Any] = {
                "project_name": str(resolved_project),
                "cluster_name": str(resolved_cluster),
                "normalized_service": str(service or "django"),
                "http.method": str(method or "GET"),
                "http.route": str(route),
                "metric_source": "tp_trace_sdk",
            }

            # Counter streams from forked workers must remain distinct. The dashboard
            # sums across this bounded identity label when calculating request totals.
            current_pid = os.getpid()
            cached_ident = self._cached_identity
            if cached_ident is not None and cached_ident[0] == current_pid:
                worker_identity = cached_ident[1]
            else:
                worker_identity = get_process_worker_identity(prefix=self.worker_id_prefix)
                self._cached_identity = (current_pid, worker_identity)
            attributes["worker_id"] = worker_identity

            key = tuple(sorted((str(k), str(v)) for k, v in attributes.items()))
            owner = (str(resolved_project), str(resolved_cluster))
            with self._metric_series_lock:
                if key not in self._repeated_query_series:
                    if len(self._repeated_query_series) < self.metric_cardinality_limit:
                        self._repeated_query_series.add(key)
                        self._repeated_query_owners.add(owner)
                    else:
                        if owner not in self._repeated_query_owners:
                            owner = ("__other__", "__other__")
                        self.record_cardinality_grouping(
                            service=str(service or "django"),
                            scope="repeated_queries",
                            cause="repeated_query_series_limit",
                            project_name=owner[0],
                            cluster_name=owner[1],
                        )
                        # Keep counts while bounding every varying dimension,
                        # including tenant and owner values.
                        attributes = {
                            "project_name": owner[0],
                            "cluster_name": owner[1],
                            "normalized_service": "__other__",
                            "http.method": "__other__",
                            "http.route": "__other__",
                            "metric_source": "tp_trace_sdk",
                            "worker_id": worker_identity,
                        }
            self.repeated_query_affected_requests_total.add(1, attributes)
        except Exception as exc:
            logger.debug("Failed to record repeated query anomaly metric: %s", exc)


def create_red_metrics_recorder(
    config: Optional[SDKConfig] = None,
    metric_readers: Optional[List[MetricReader]] = None,
    resource: Optional[Resource] = None,
) -> RedMetricsRecorder:
    """Create the custom metrics recorder with bounded instrument views."""
    if metric_readers is None:
        readers: List[MetricReader] = []
        if config and not config.disabled and getattr(config, "metrics_enabled", True):
            if getattr(config, "metrics_endpoint", None):
                otlp_metrics_ep = config.metrics_endpoint
            else:
                base_ep = config.endpoint.rstrip("/")
                otlp_metrics_ep = base_ep if base_ep.endswith("/v1/metrics") else f"{base_ep}/v1/metrics"

            try:
                from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
                from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader, AggregationTemporality
                from opentelemetry.sdk.metrics import Counter as SDKCounter, Histogram as SDKHistogram
                from tp_trace.exporter import SafeMetricExporter
                raw_exporter = OTLPMetricExporter(
                    endpoint=otlp_metrics_ep,
                    headers=config.headers or None,
                    # Remote write requires cumulative sums and histograms.
                    preferred_temporality={
                        SDKCounter: AggregationTemporality.CUMULATIVE,
                        SDKHistogram: AggregationTemporality.CUMULATIVE,
                    },
                )
                safe_exporter = SafeMetricExporter(raw_exporter, endpoint=otlp_metrics_ep)
                interval_ms = getattr(config, "metrics_export_interval_millis", 60000)
                reader = PeriodicExportingMetricReader(
                    safe_exporter,
                    export_interval_millis=interval_ms,
                    export_timeout_millis=interval_ms,
                )
                readers.append(reader)
                logger.info(
                    "tp_trace: Configured OTLP metrics export to %s (interval=%dms)", otlp_metrics_ep, interval_ms
                )
            except Exception as exc:
                logger.warning("tp_trace: Failed to configure OTLPMetricExporter: %s", exc)
    else:
        readers = metric_readers

    raw_cardinality = getattr(config, "metric_cardinality_limit", 5000) if config else 5000
    try:
        resolved_cardinality = max(1, int(raw_cardinality))
    except (ValueError, TypeError):
        resolved_cardinality = 5000

    view_kwargs: Dict[str, Any] = {}
    try:
        import inspect

        if "aggregation_cardinality_limit" in inspect.signature(View.__init__).parameters:
            # Provide sufficient headroom above tp_trace software limit so the overflow
            # series (__other__) can be recorded without being collapsed by OTel SDK's built-in
            # overflow sentinel ({"otel.metric.overflow": True}, default 2000).
            view_kwargs["aggregation_cardinality_limit"] = max(10000, resolved_cardinality * 2)
    except Exception:
        pass

    views: List[View] = []
    if view_kwargs:
        views.append(View(instrument_name="apm_repeated_query_affected_requests_total", **view_kwargs))
        views.append(View(instrument_name="apm_cardinality_grouping_total", **view_kwargs))
        views.append(View(instrument_name="apm_request_time_breakdown_milliseconds_total", **view_kwargs))

    if resource is None:
        res_attrs: Dict[str, Any] = {}
        if config:
            if config.project_name:
                res_attrs["service.name"] = config.project_name
                res_attrs["project_name"] = config.project_name
            if config.cluster_name:
                res_attrs["cluster_name"] = config.cluster_name
            if config.environment:
                res_attrs["deployment.environment"] = config.environment
        resource = Resource.create(res_attrs)

    # Institute tags stay on traces but must not split SDK metric resources.
    resource = Resource(
        {key: value for key, value in resource.attributes.items()
         if key not in {"institute", "institute.subdomain"}},
        schema_url=resource.schema_url,
    )
    provider = MeterProvider(
        resource=resource,
        metric_readers=readers,
        views=views,
    )
    return RedMetricsRecorder(meter_provider=provider, config=config, readers=readers)


def init_metrics(
    config: Optional[SDKConfig] = None,
    metric_readers: Optional[List[MetricReader]] = None,
    resource: Optional[Resource] = None,
) -> RedMetricsRecorder:
    """Initialize the global RED metrics recorder."""
    global _ACTIVE_RECORDER
    recorder = create_red_metrics_recorder(
        config=config,
        metric_readers=metric_readers,
        resource=resource,
    )
    _ACTIVE_RECORDER = recorder
    return recorder


def get_metrics_recorder() -> Optional[RedMetricsRecorder]:
    """Get the active RED metrics recorder, if initialized."""
    return _ACTIVE_RECORDER


def set_metrics_recorder(recorder: Optional[RedMetricsRecorder]) -> None:
    """Set or override the active RED metrics recorder."""
    global _ACTIVE_RECORDER
    _ACTIVE_RECORDER = recorder


def record_request(
    *,
    method: str,
    route: str,
    status_code: int,
    error: bool,
    duration_ms: float,
    service: str = "django",
    operation: Optional[str] = None,
    project_name: Optional[str] = None,
    cluster_name: Optional[str] = None,
    extra_attributes: Optional[Dict[str, Any]] = None,
) -> None:
    """Record request RED metrics using the active recorder.

    Idempotent and safe: if no recorder is active or disabled, this is a no-op.
    """
    recorder = _ACTIVE_RECORDER
    if recorder is None:
        return

    if recorder.config and recorder.config.disabled:
        return

    recorder.record_request(
        method=method,
        route=route,
        status_code=status_code,
        error=error,
        duration_ms=duration_ms,
        service=service,
        operation=operation,
        project_name=project_name,
        cluster_name=cluster_name,
        extra_attributes=extra_attributes,
    )


def record_dependency_span(
    *,
    service: str,
    operation: str,
    duration_ms: float,
    error: bool = False,
    span_kind: str = "SPAN_KIND_CLIENT",
    route: Optional[str] = None,
    db_instance: Optional[str] = None,
    db_system: Optional[str] = None,
    http_method: Optional[str] = None,
    status_code: Optional[Any] = None,
    project_name: Optional[str] = None,
    cluster_name: Optional[str] = None,
    subdomain: Optional[str] = None,
    extra_attributes: Optional[Dict[str, Any]] = None,
) -> None:
    """Record RED metrics for a completed dependency span.

    Idempotent and safe: if no recorder is active or disabled, this is a no-op.
    """
    recorder = _ACTIVE_RECORDER
    if recorder is None:
        return

    if recorder.config and recorder.config.disabled:
        return

    recorder.record_dependency_span(
        service=service,
        operation=operation,
        duration_ms=duration_ms,
        error=error,
        span_kind=span_kind,
        route=route,
        db_instance=db_instance,
        db_system=db_system,
        http_method=http_method,
        status_code=status_code,
        project_name=project_name,
        cluster_name=cluster_name,
        subdomain=subdomain,
        extra_attributes=extra_attributes,
    )


def record_repeated_query_affected_request(
    *,
    method: str,
    route: str,
    service: str = "django",
    project_name: Optional[str] = None,
    cluster_name: Optional[str] = None,
    extra_attributes: Optional[Dict[str, Any]] = None,
) -> None:
    """Record one request affected by a repeated-query candidate.

    Idempotent and safe: if no recorder is active or disabled, this is a no-op.
    """
    recorder = _ACTIVE_RECORDER
    if recorder is None:
        return

    if recorder.config and recorder.config.disabled:
        return

    recorder.record_repeated_query_affected_request(
        method=method,
        route=route,
        service=service,
        project_name=project_name,
        cluster_name=cluster_name,
        extra_attributes=extra_attributes,
    )


record_repeated_query_pattern = record_repeated_query_affected_request


def record_cardinality_grouping(
    *,
    service: str,
    scope: str,
    cause: str,
    project_name: Optional[str] = None,
    cluster_name: Optional[str] = None,
) -> None:
    """Record diagnostic count of an observation grouped into __other__ using the active recorder."""
    recorder = _ACTIVE_RECORDER
    if recorder is None:
        return

    if recorder.config and recorder.config.disabled:
        return

    recorder.record_cardinality_grouping(
        service=service,
        scope=scope,
        cause=cause,
        project_name=project_name,
        cluster_name=cluster_name,
    )


def record_request_time_breakdown(
    *,
    breakdown: Dict[Tuple[str, str, str], float],
    project_name: Optional[str] = None,
    cluster_name: Optional[str] = None,
) -> None:
    """Record exact per-request time breakdown milliseconds using the active recorder.

    Idempotent and safe: if no recorder is active or disabled, this is a no-op.
    """
    recorder = _ACTIVE_RECORDER
    if recorder is None:
        return

    if recorder.config and recorder.config.disabled:
        return

    recorder.record_request_time_breakdown(
        breakdown=breakdown,
        project_name=project_name,
        cluster_name=cluster_name,
    )


def record_request_time_breakdown_dropped(
    *,
    reason: str,
    count: int = 1,
    normalized_service: Optional[str] = None,
    project_name: Optional[str] = None,
    cluster_name: Optional[str] = None,
) -> None:
    """Record dropped breakdown intervals or evicted span-parent links using the active recorder."""
    recorder = _ACTIVE_RECORDER
    if recorder is None:
        return

    if recorder.config and recorder.config.disabled:
        return

    recorder.record_request_time_breakdown_dropped(
        reason=reason,
        count=count,
        normalized_service=normalized_service,
        project_name=project_name,
        cluster_name=cluster_name,
    )
