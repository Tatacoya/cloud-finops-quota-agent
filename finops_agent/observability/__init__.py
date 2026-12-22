"""Observability package: PII redaction, structured JSON logs, OTel tracing, and ADK plugin."""

from finops_agent.observability.logging import (
    StructuredJsonFormatter,
    clear_log_context,
    configure_logging,
    get_logger,
    set_log_context,
)
from finops_agent.observability.pii import (
    RedactionReport,
    redact_text,
    redact_text_with_report,
    redact_value,
)
from finops_agent.observability.plugin import (
    FinOpsObservabilityPlugin,
    IntentOutcomeRecord,
    ToolOutcomeEntry,
    classify_intent,
)
from finops_agent.observability.tracing import (
    RedactingSpanExporter,
    configure_tracing,
    get_memory_exporter,
    get_tracer,
    set_safe_span_attributes,
    traced_span,
)

__all__ = [
    "FinOpsObservabilityPlugin",
    "IntentOutcomeRecord",
    "RedactingSpanExporter",
    "RedactionReport",
    "StructuredJsonFormatter",
    "ToolOutcomeEntry",
    "classify_intent",
    "clear_log_context",
    "configure_logging",
    "configure_tracing",
    "get_logger",
    "get_memory_exporter",
    "get_tracer",
    "redact_text",
    "redact_text_with_report",
    "redact_value",
    "set_log_context",
    "set_safe_span_attributes",
    "traced_span",
]
