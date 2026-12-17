# Changelog

All notable changes to `tp_trace` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---
## [0.4.7] - 2026-12-17

### Changed
- Normalize spans once on the background batch export path, removing duplicate request-thread normalization.
- Resolve Django route and view once per request and reuse cached route resolution across request/view hooks.
- Read `project_name` and `cluster_name` from Resource in the request-breakdown processor instead of stamping them on every span.
- Add a fast path for rule-based sampling when no endpoint rules or ignores are configured.
- Gate Celery metadata lookups to producer and consumer spans only.
- Replace `attempt(...)` wrappers with direct exception handling on measured Django and PostgreSQL hot paths.
- Reuse constant Django view span attribute mappings.
- Cache pure route-pattern cleanup with a bounded LRU cache.

## [0.4.6] - 2026-12-16

- Remove emoji prefixes from trace span names across all integrations.
- Migrate the N+1 Detail Grafana dashboard from Prometheus to Tempo.
- Update the Trace Investigation Grafana dashboard to the dashboard.grafana.app/v2 auto-grid format and add v2 dashboard support in tests
- Use the shared observability-infra local stack with split backend/Collector pins and build the sample app on first startup.

## [0.4.5] - 2026-12-10

### Changed
- Skip creating Django middleware and template spans on unsampled requests while preserving sampled traces and request-breakdown metrics.
- Use SDK request-breakdown metrics in the Grafana Service Overview.

## [0.4.4] - 2026-12-09

### Added
- Add `bsp_schedule_delay_ms` and `bsp_max_export_batch_size` options to `tp_trace.init()` to configure batch span export delay and batch size directly without mutating `os.environ`.

### Changed
- Skip exporting unsampled (`RECORD_ONLY`) `SpanKind.INTERNAL` spans in `AllSpansBatchSpanProcessor` and `AllSpansSimpleSpanProcessor` before batch queueing or synchronous export, while preserving context propagation, sampled `INTERNAL` spans, and all non-`INTERNAL` spans for Collector RED metrics.
- Replace stateful `tail_sampling` in the development OpenTelemetry Collector configuration with stateless head-based `filter/drop_unsampled` filtering on `tp_trace.sampled == true`, and route SQL spans through dedicated `routing/spanmetrics` sanitization and error-scrubbing pipelines.

## [0.4.3] - 2026-12-08

### Changed
- Move PostgreSQL SQL sanitization from the SDK request path to the OpenTelemetry Collector (`redaction/sql` with probe-based fail-closed checks and PostgreSQL error detail scrubbing). Deploy the Collector SQL sanitization pipeline before upgrading to `0.4.3`.
- Emit bounded `db.query.text` (max 4,096 characters) with fixed `"db.query"` span name and `normalized.operation` from the SDK PostgreSQL integration, dropping duplicate `db.statement`, `db.statement.fingerprint`, `db.statement.full`, `db.query.summary`, and `resource.name` attributes.
- Update `normalize.py` and the `operation_details` Grafana dashboard to avoid copying raw SQL into `normalized.operation` and to select `span.db.query.text`.

## [0.4.2] - 2026-12-01

### Added
- Emit exact per-request time breakdown metrics (`apm_request_time_breakdown_milliseconds_total` and `apm_request_time_breakdown_dropped_total`) via `RequestBreakdownSpanProcessor` with bounded active-request tracking and cardinality-cap grouping.

## [0.4.1] - 2026-11-04

### Changed
- Remove institute and institute subdomain from application metric dimensions and Collector spanmetrics aggregation to prevent high-cardinality Prometheus series.
- Preserve institute metadata on trace spans so Tempo-based investigation and trace filtering continue to work.
- Remove the institute filter from the operation-details dashboard, while retaining project, service, connection-pool, and operation drill-downs.

## [0.4.0] - 2026-11-04

### Changed
- Replace native SDK RED aggregation with cumulative Collector spanmetrics (`apm_calls_total` and `apm_duration_milliseconds_*`). Request, error, and duration metrics are calculated before trace-storage filtering; internal framework spans are excluded.
- Export sampled and `RECORD_ONLY` spans from the SDK. The Collector honors the SDK sampling decision and preserves error spans before sending retained spans to Tempo; no tail sampling is introduced.
- Move RED cardinality control to the Collector with a 5,000-combination cap per resource aggregation and five-minute metric/series expiration. Remove ephemeral worker resource attributes before RED aggregation while retaining worker identities on SDK diagnostic and N+1 counters.
- Update Grafana dashboards for Collector-generated RED metrics, service-level cardinality and overflow counts, and service overviews covering all operations with endpoint drill-downs.

### Added
- Export the existing `db.connection.pool` span attribute as a spanmetrics dimension. PgBouncer catalog rows and detail pages isolate pooled PostgreSQL queries while retaining them in overall PostgreSQL query totals.
- Add live probes for worker counter identity and PgBouncer metric/trace filtering, extend sampling coverage, and add an export-overhead benchmark.
- Expand the development sample app with e-commerce, analytics, chaos workflows, and configurable tenant traffic.

### Fixed
- Preserve selected dashboard filters across navigation without duplicate URL parameters.
- Finalize aborted Django requests with normalized routes.
- Recover legacy OpenTelemetry batch workers after fork when the SDK reset hook is missing, and warn on export-queue failures instead of silently undercounting.
- Derive missing metric error labels from span status while preserving explicit overrides, and normalize modern HTTP response status attributes for RED queries.

---

## [0.3.0] - 2026-11-02

### Added
- **Bounded Cardinality Diagnostics & Safeguards**:
  - Implemented configurable cardinality caps with headroom per scope and service (`routes=5000`, `operations=1000`, `services=100`).
  - Added observable gauges `apm_cardinality_tracked` and `apm_cardinality_limit` with multi-worker support.
  - Emitted `apm_cardinality_grouping_total` counter for observations grouped into `__other__`.
  - Added dedicated Cardinality Safeguards & Limits table to `collector_monitoring` dashboard showing cluster-wide distinct counts and total overflow.
- **Collector Ansible Firewall Automation**:
  - Added automated iptables firewall rules for OpenTelemetry Collector deployment, securing OTLP ingress ports (`4317`/`4318`) and observability push endpoints (`4327`/`9090`).
- **Telemetry Configuration Sharing**:
  - Shared canonical OpenTelemetry Collector, Prometheus, and Tempo configurations between local development and production Ansible roles.

### Changed
- **Delta Metric Temporality & Pipeline Bounding**:
  - Configured SDK metrics to default to delta temporality for scalable multi-worker aggregation.
  - Added `deltatocumulative` processor in Collector pipeline with worker stream expiry (`max_stale: 5m`, `max_streams: 50000`) to bound memory.
- **Collector Monitoring Dashboard Hierarchy**:
  - Reorganized `collector_monitoring` dashboard into an unbroken 3x2 grid of key collector health indicators (CPU, Memory, Ingestion, Export, Drops, Queue), followed by application cardinality safeguards.
- **OpenTelemetry Attribute Mutation Isolation**:
  - Isolated span attribute mutations behind `BoundedAttributes` compatibility shims, safely handling immutable attribute dictionaries across OpenTelemetry versions.

### Fixed
- **Telemetry Safety & Sensitive Data Sanitization**:
  - Prevented telemetry failures during Django response processing from affecting application requests.
  - Sanitized sensitive data (tokens, passwords, session IDs, authorization headers) in database and HTTP span attributes.
  - Preserved application return values and original exceptions when setting span status.
- **Multi-Worker Metric Aggregation & Sparse Panels**:
  - Fixed multi-worker integer call counts and aggregation in Grafana dashboards, resolving sparse panels and extrapolation anomalies.
- **Explore Links & Datasource Resolution**:
  - Fixed quote escaping in Operation Details Explore drilldown links and dynamically resolved Tempo datasource UIDs.

---

## [0.2.0] - 2026-10-29

### Added
- **Native SDK-Level RED Metrics**:
  - Implemented sampling-independent, in-process RED metrics (`calls_total`, `duration_milliseconds_bucket`) for 100% of Django requests and dependency operations (PostgreSQL, Redis, Requests, Celery, Boto/S3).
  - Telemetry is recorded directly via `RedSpanProcessor`, eliminating dependency on Collector-derived `spanmetrics` and trace-sampling rates.
  - Added bounded worker identity and project/cluster tagging with strict cardinality limits.
- **Repeated Database Query Anomaly Detection (N+1)**:
  - In-process tracking and anomaly detection for duplicate query loops within Django requests with configurable threshold gating (default: 15 queries).
  - Emits low-cardinality `apm_repeated_query_affected_requests_total` metric.
  - Attaches top candidate query patterns and execution stats to root spans for investigation.
  - Added dedicated Grafana `n_plus_one_detail` dashboard.
- **OpenTelemetry Collector Ansible Automation**:
  - Added Ansible playbooks and role templates for deploying and managing the OpenTelemetry Collector across application server hosts.
- **Offline PromQL Dashboard Testing**:
  - Added automated offline contract testing (`tests/test_red_dashboard_contract.py`) validating dashboard PromQL queries using `promtool`.

### Changed
- **Migrated Django Tracing to Official OpenTelemetry Standards**:
  - Removed deprecated middleware-based initialization in favor of clean handler integration.
  - Removed `spanmetrics` connector from dev and deployment Collector configurations in favor of native SDK-emitted metrics.
- **Dashboard Query Fallbacks**:
  - Updated `service_catalog` and `operational_issues` dashboards to query native RED metrics (`duration_milliseconds_bucket` and `calls_total` with `db_system` filters) while maintaining fallback compatibility for legacy `apm_*` series.

### Fixed
- **Sampler Span Attributes and Tracestate Propagation**:
  - Fixed `RemoteParentAwareSampler` and `RecordOnlySampler` to preserve span-start attributes and remote parent W3C `trace_state`.
- **Telemetry Safety Guards**:
  - Strengthened wrapper guards in `src/tp_trace/safety.py` across all integrations to prevent telemetry failures from altering application behavior or exceptions.
- **Ansible Scrape Port Configuration**:
  - Parameterized internal telemetry scrape target in the Ansible Collector template using `otel_collector_internal_metrics_port`.
- **Traffic Generator Service Flag Logic**:
  - Fixed Bash boolean operator precedence in `generate_traffic.sh` to correctly isolate `--n-plus-one` and combined service flags.

---

## [0.1.6] - 2026-10-22

### Added
- **Celery Distributed Tracing & Task Visibility**:
  - Automatic tracing for Celery task publication (`celery.apply_async`) and execution (`celery.run`) with W3C distributed trace context propagation.
  - Collector-derived RED metrics (rate, error, duration) generated via the OpenTelemetry Collector's spanmetrics connector without application process overhead.
  - Strict task operation cardinality bounding (max 256 admitted task names) to protect Prometheus storage against cardinality explosion.
  - Added `opentelemetry-instrumentation-celery>=0.54b1` dependency.
- **Developer Experience & Local Environment**:
  - Added MinIO S3 service to local development Docker Compose stack for storage testing.
  - Added pre-commit configuration and `make format` target using `ruff`.
  - Extended CI test matrix to Python 3.10+ with `ruff` and `mypy` validation while preserving Python 3.8 support.

### Changed
- **Removed Legacy `tp_dog` Aliases & Configuration**:
  - Configuration resolves exclusively from `TP_TRACE_*` (and standard `OTEL_*`) environment variables; legacy `TP_DOG_*` variables and settings are no longer supported.
  - Removed deprecated aliases (`TpDogMiddleware`, `TpDogRuleBasedSampler`, `create_tp_dog_sampler`, and legacy `tp_dog` client hooks).

### Fixed
- **Dashboard Operation Dropdown & Queries**:
  - Filtered internal child spans (`SPAN_KIND_INTERNAL`) and non-endpoint operations from the Grafana Operation dropdown.
  - Fixed regex extraction to prevent SQL query truncation at double quotes in APM dashboards.

---

## [0.1.5] - 2026-10-21

### Performance
- Changed the default SDK metrics export interval from 5 seconds to 60 seconds. `TP_TRACE_METRICS_EXPORT_INTERVAL_MILLIS` and the explicit configuration argument can override it.
- Reduced the HTTP duration histogram from 11 to 8 explicit boundaries (12 to 9 bucket series including `+Inf`).
- Optimized Grafana queries to focus on active telemetry and avoid duplicate request counts.

### Changed
- Improved operation filtering and latency visualizations in the Grafana dashboards.
- Reorganized the documentation around setup, deployment, and investigation workflows.

---

## [0.1.4] - 2026-10-15

### Fixed
- **Django AppRegistry & Early Import Safety**:
  - Deferred patching of `django.contrib.auth` and third-party cache backends (`django_redis.cache.RedisCache`, `django_redis.client.default.DefaultClient`) using `when_imported()`.
  - Deferred Django REST Framework (`rest_framework.views`) view patching if not already loaded in `sys.modules`.
  - Eliminates `AppRegistryNotReady` errors when instrumenting Django before `django.setup()` or during ASGI/WSGI module bootstrapping.
- **Unintended Database Queries on Public Endpoints**:
  - Guarded user attribute extraction in `_set_user()` by verifying `hasattr(request, "_cached_user")` before inspecting `request.user.is_authenticated`.
  - Prevents evaluating `SimpleLazyObject` on unauthenticated/anonymous requests, preventing redundant `SELECT ... FROM auth_user` SQL queries on public endpoints.
- **Thread-Safe Middleware Instrumentation**:
  - Replaced mutable monkeypatching of Django's `load_middleware` with a one-time patch on `django.core.handlers.base.import_string`.
  - Protected middleware wrapping with an execution-gated `ContextVar` (`_active_middleware_integration`), eliminating race conditions during concurrent worker thread initialization.
- **Empty-State Dashboard Resilience**:
  - Added `or vector(0)` fallbacks to Prometheus expressions across Service Catalog, Service Overview, and Operation Details Grafana dashboards, preventing NaN/broken visualization when metric streams are idle.

### Performance
- **Redis Memory Allocation Bounds**:
  - Added argument-level string length truncation in `_stringify_cmd_arg` before string decoding and command concatenation.
  - Bounds memory allocation when logging large cached objects or multi-megabyte payloads in Redis commands (`SET`, `MSET`).

### Added
- **AWS Integration Test Coverage**:
  - Added `botocore` to development test dependencies and extended automated regression tests covering Boto3/S3 client instrumentation.

---

## [0.1.3] - 2026-10-14

### Fixed
- **Django Response Serialization & Cache Pickling**:
  - Removed unpicklable OpenTelemetry `Span` references (`request._tp_span` and `response._tp_parent_span`) containing thread locks (`_thread.RLock`).
  - Stored response parent spans out-of-band in a `weakref.WeakKeyDictionary` (`_RESPONSE_PARENT_SPANS`).
  - Resolves `TypeError: cannot pickle '_thread.RLock' object` when caching HTTP responses with Django's `cache_page`, `UpdateCacheMiddleware`, and `django_redis`.
- **PostgreSQL Connection Access Guard**:
  - Guarded database connection wrapping behind `django.apps.apps.ready`.
  - Filtered connections using `connections.all(initialized_only=True)` to prevent premature connection instantiation and dummy settings assignment before Django finishes initializing.

---

## [0.1.2] - 2026-10-14

### Fixed
- **Tempo TraceQL Query Timeout**:
  - Replaced unindexed regex matching (`span.normalized.service =~ ...`) and disjunctive OR conditions (`kind = server || kind = client`) with indexed exact matches (`span.normalized.service = "${service:raw}"`) in the Operation Details dashboard waterfall panel.
  - Reduced query execution latency from >50s timeouts (`context deadline exceeded`) down to under 0.5s for 3-hour to 24-hour search windows.
- **Datasource & Data Proxy Timeout**:
  - Configured `timeout: 120` in Grafana Tempo datasource provisioning (`datasources.yaml`).
  - Added `GF_DATAPROXY_TIMEOUT=120` to Grafana container environment in `docker-compose.yml`.
- **Collector Metric Cardinality & Deduplication**:
  - Excluded intrinsic `span.name` from the OpenTelemetry Collector's `spanmetrics` connector (`exclude_dimensions: [span.name]`), eliminating duplicate `span_name` metric series that mirrored `normalized_operation`.
  - Guarded `normalized.operation` OTTL transformation to preserve existing SDK-normalized operations from being overwritten.
- **Service Catalog Active Filtering**:
  - Filtered out inactive services with zero throughput (`0 req/s` and `0 Total Calls`) from the Service Catalog dashboard overview table.
- **Table Visual Polish**:
  - Moved the `Status Code` column to the far right in the Operation Details trace table with subtle text coloring instead of high-saturation badge highlights.

---

## [0.1.1] - 2026-10-12

### Added
- **PgBouncer Connection Timing**: Added `🔹 pgbouncer.connect` client-to-PgBouncer connection establishment span wrapping `get_new_connection()`, measuring genuine TCP/SSL handshake and authentication latency.
- **PgBouncer Query Tagging**: Explicitly tagged all database queries routed through PgBouncer with `db.connection.pool: "pgbouncer"`, `net.peer.port: 6432`, and `server.port: 6432`.
- **Query Parameter Visibility in Tempo**:
  - `http.target` in incoming Django requests now retains full query parameters (`/path?query`), allowing direct search and display in Tempo headers.
  - Added `http.target` and `url.query` attributes to outgoing `requests` client spans.
- **Unmasked Redis Commands & Data**:
  - Replaced OpenTelemetry's default argument masking (`COMMAND ? ?`) with full-argument stringification (`_tp_trace_format_command_args`). Commands, keys, and values are exposed unmasked in `db.statement`, `redis.raw_command`, and `redis.command`.
  - Added unmasked Redis statement generation to Django `django-redis` cache spans (`django_redis.cache.*`).
  - Exposed real Redis connection endpoints (`net.peer.name` and `net.peer.port`) by default.
- **Dashboard Command & Statement Table**: Added a dedicated `Command / Statement` column to Service Overview and Operation Details dashboard tables for inspecting SQL and Redis queries.

### Changed
- **Route Normalization & Multi-Tenant Clean Grouping**:
  - Root span name (`span.name`) and `http.route` strictly use canonical low-cardinality route templates (`/api/courses/<pk>/`), ensuring consistent grouping across multiple client subdomains and preventing metric cardinality explosion.
  - Concrete request targets (`/path?query`) and query parameters are captured under `http.target` and `url.query` as span attributes for trace-level inspection.
- **Service Overview & Operation Details Dashboards**:
  - Removed the redundant "Recent Distributed Traces & Flamegraph Waterfalls" panel from the Service Overview dashboard, keeping it focused on service golden signals and the Operations Summary table.
  - Updated the Operation Details dashboard trace table to display "Full URL" (`url.full`), "Target Route (with Query)" (`http.target`), and "Query Params" (`url.query`), providing the exact full URL and query parameters for individual traces upon drilldown.

### Fixed
- **PgBouncer Flamegraph Double-Counting**: Removed synthetic outer `pgbouncer.pool_wait` span that previously wrapped PostgreSQL queries, ensuring exactly one query span per SQL statement and eliminating artificial duration nesting in Tempo flamegraphs.
- **Low-RPS Dashboard Rendering**: Resolved issues where low-throughput services (< 1 RPS / 3 traces) failed to display dots and dynamic axes in Grafana APM charts.
- **DRF Import Order**: Deferred Django REST Framework imports in the Django integration to eliminate startup deadlocks and circular imports.
- **Tempo Port Collision**: Updated Tempo docker host mapping to port `4328` to avoid port conflict with standard OpenTelemetry Collector on `4318`.

---

## [0.1.0] - 2026-10-09

### Added
- **Core SDK & Packaging**: Initial release of `tp_trace` (renamed from `tp_dog`), a high-performance OpenTelemetry Python Observability SDK.
- **Django Integration**:
  - Inbound WSGI request lifecycle tracing (`traced_get_response`).
  - Automatic URL route normalization (`http.route`) and view name resolution (`django.view`).
  - Template rendering spans with nesting configuration (`trace_nested_templates`).
  - Institute multi-tenant tagging (`institute.subdomain`).
  - W3C distributed trace context propagation (`traceparent`, `baggage`).
- **PostgreSQL Integration**:
  - Database query tracing via Django native `execute_wrappers` and DB cursor wrappers.
  - Multi-database support with database instance tagging (`db.name`, `db.instance`).
  - Query operation normalization and SQL statement sanitization.
- **Redis Integration**:
  - Official OpenTelemetry `RedisInstrumentor` integration for `redis-py` and `redis.asyncio`.
  - Re-entrancy guard to suppress downstream driver spans during high-level Django cache operations.
- **HTTP Client Integration (`requests`)**:
  - Outbound HTTP call tracing with `RequestsInstrumentor`.
  - W3C traceparent header injection.
  - Peer service and server address resolution.
- **AWS S3 / Boto3 Integration**:
  - Botocore instrumentation for AWS S3 and cloud storage API calls.
- **Metrics & Sampling**:
  - RED metric generation (calls, error counts, latency histograms) compatible with Prometheus.
  - Ratio-based head sampling and endpoint-specific sample rate rules (`endpoint_sample_rules`).
  - Route ignoring rules (`ignore_endpoints`).
- **Grafana APM Dashboards**:
  - Service Catalog dashboard with Watchdog anomaly detection cards.
  - Needs Attention incident overview.
  - Service Overview, Operation Details, and Service Errors dashboards.
