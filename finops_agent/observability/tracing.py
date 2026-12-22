"""OpenTelemetry distributed tracing with PII-redacting span export.

Supports Google Cloud Trace (``cloud_trace``), console output (``console``),
an in-memory exporter for deterministic tests (``memory``), and a safe no-op
mode (``none``) for offline/CI execution.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Span, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from finops_agent.observability.pii import redact_text, redact_value

_TRACER_NAME = "finops_agent"
_active_provider: TracerProvider | None = None
_memory_exporter: InMemorySpanExporter | None = None


def _sanitize_attr_value(key: str, value: Any) -> Any:
    """Sanitize a single OpenTelemetry attribute value while keeping valid types."""
    redacted = redact_value({key: value})[key]
    if isinstance(redacted, (bool, int, float, str)):
        return redacted
    if isinstance(redacted, (list, tuple)):
        return tuple(
            item if isinstance(item, (bool, int, float, str)) else redact_text(str(item))
            for item in redacted
        )
    return redact_text(str(redacted))


def set_safe_span_attributes(span: Span, attributes: Mapping[str, Any]) -> None:
    """Attach PII-redacted attributes to an active OpenTelemetry span."""
    if not span.is_recording():
        return
    for key, value in attributes.items():
        if value is None:
            continue
        span.set_attribute(key, _sanitize_attr_value(key, value))


class RedactingSpanExporter(SpanExporter):
    """Defense-in-depth wrapper that scrubs span attributes/events on export."""

    def __init__(self, delegate: SpanExporter) -> None:
        self._delegate = delegate

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        for span in spans:
            raw_attrs = getattr(span, "_attributes", None)
            if isinstance(raw_attrs, dict):
                for key in list(raw_attrs.keys()):
                    raw_attrs[key] = _sanitize_attr_value(str(key), raw_attrs[key])
            elif raw_attrs is not None and hasattr(raw_attrs, "_dict"):
                # BoundedAttributes stores its backing mapping on `_dict` in OTel SDK.
                backing = raw_attrs._dict
                for key in list(backing.keys()):
                    backing[key] = _sanitize_attr_value(str(key), backing[key])
            for event in getattr(span, "_events", ()) or ():
                ev_attrs = getattr(event, "_attributes", None)
                if isinstance(ev_attrs, dict):
                    for key in list(ev_attrs.keys()):
                        ev_attrs[key] = _sanitize_attr_value(str(key), ev_attrs[key])
        return self._delegate.export(spans)

    def shutdown(self) -> None:
        self._delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._delegate.force_flush(timeout_millis=timeout_millis)


def configure_tracing(
    *,
    exporter_mode: str = "none",
    service_name: str = "cloud-finops-quota-agent",
    service_version: str = "0.1.0",
    environment: str = "local",
    gcp_project_id: str | None = None,
    set_global: bool = True,
) -> TracerProvider:
    """Initialize OpenTelemetry tracing and W3C TraceContext propagation."""
    global _active_provider, _memory_exporter

    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": service_version,
            "deployment.environment": environment,
            "gen_ai.system": "gcp.vertex_ai",
        }
    )
    provider = TracerProvider(resource=resource)
    mode = exporter_mode.lower().strip()

    if mode == "cloud_trace":
        from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter

        exporter: SpanExporter = CloudTraceSpanExporter(project_id=gcp_project_id or None)
        provider.add_span_processor(BatchSpanProcessor(RedactingSpanExporter(exporter)))
        _memory_exporter = None
    elif mode == "console":
        provider.add_span_processor(
            SimpleSpanProcessor(RedactingSpanExporter(ConsoleSpanExporter()))
        )
        _memory_exporter = None
    elif mode == "memory":
        _memory_exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(RedactingSpanExporter(_memory_exporter)))
    elif mode == "none":
        _memory_exporter = None
    else:
        raise ValueError(
            f"Unsupported FINOPS_TRACE_EXPORTER={exporter_mode!r}. "
            "Expected one of: none, console, memory, cloud_trace."
        )

    propagate.set_global_textmap(TraceContextTextMapPropagator())
    _active_provider = provider
    if set_global:
        # OpenTelemetry only allows setting the global provider once per process.
        current = trace.get_tracer_provider()
        if not isinstance(current, TracerProvider):
            trace.set_tracer_provider(provider)
    return provider


def get_tracer(name: str = _TRACER_NAME) -> trace.Tracer:
    """Return a tracer bound to the configured provider (or global fallback)."""
    if _active_provider is not None:
        return _active_provider.get_tracer(name)
    return trace.get_tracer(name)


def get_memory_exporter() -> InMemorySpanExporter | None:
    """Return the active in-memory span exporter when ``exporter_mode='memory'``."""
    return _memory_exporter


@contextmanager
def traced_span(
    name: str,
    attributes: Mapping[str, Any] | None = None,
) -> Iterator[Span]:
    """Context manager creating a PII-safe span with automatic error status."""
    tracer = get_tracer()
    with tracer.start_as_current_span(name) as span:
        if attributes:
            set_safe_span_attributes(span, attributes)
        try:
            yield span
        except Exception as exc:
            span.set_status(Status(StatusCode.ERROR, redact_text(str(exc))))
            span.add_event(
                "exception",
                attributes={
                    "exception.type": type(exc).__name__,
                    "exception.message": redact_text(str(exc)),
                },
            )
            raise
