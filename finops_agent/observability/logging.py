"""Structured JSON logging compatible with Google Cloud Logging.

Every log record is automatically enriched with active OpenTelemetry trace/span
identifiers and passed through active PII/secret redaction prior to output.
"""

from __future__ import annotations

import contextvars
import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace

from finops_agent.observability.pii import redact_text, redact_value

# Per-task correlation context (safe across concurrent asyncio invocations).
_invocation_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "finops_invocation_id", default=None
)
_session_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "finops_session_id", default=None
)
_agent_name_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "finops_agent_name", default=None
)

_STANDARD_RECORD_ATTRS = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()
) | {
    "message",
    "asctime",
    "taskName",
}


def set_log_context(
    *,
    invocation_id: str | None = None,
    session_id: str | None = None,
    agent_name: str | None = None,
) -> None:
    """Bind correlation identifiers for the current async execution context."""
    if invocation_id is not None:
        _invocation_id_var.set(invocation_id)
    if session_id is not None:
        _session_id_var.set(session_id)
    if agent_name is not None:
        _agent_name_var.set(agent_name)


def clear_log_context() -> None:
    """Clear bound correlation identifiers for the current async context."""
    _invocation_id_var.set(None)
    _session_id_var.set(None)
    _agent_name_var.set(None)


class StructuredJsonFormatter(logging.Formatter):
    """Formats Python log records as single-line, PII-redacted JSON objects."""

    def __init__(
        self,
        *,
        service_name: str = "cloud-finops-quota-agent",
        service_version: str = "0.1.0",
        environment: str = "local",
        gcp_project_id: str | None = None,
    ) -> None:
        super().__init__()
        self.service_name = service_name
        self.service_version = service_version
        self.environment = environment
        self.gcp_project_id = gcp_project_id

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "severity": record.levelname,
            "logger": record.name,
            "service": self.service_name,
            "version": self.service_version,
            "environment": self.environment,
            "message": redact_text(record.getMessage()),
        }

        # Attach OpenTelemetry trace and span correlation fields when active.
        span_ctx = trace.get_current_span().get_span_context()
        if span_ctx and span_ctx.is_valid:
            trace_hex = f"{span_ctx.trace_id:032x}"
            span_hex = f"{span_ctx.span_id:016x}"
            payload["trace_id"] = trace_hex
            payload["span_id"] = span_hex
            payload["logging.googleapis.com/spanId"] = span_hex
            payload["logging.googleapis.com/trace_sampled"] = bool(span_ctx.trace_flags.sampled)
            if self.gcp_project_id:
                payload["logging.googleapis.com/trace"] = (
                    f"projects/{self.gcp_project_id}/traces/{trace_hex}"
                )

        # Attach async correlation IDs if present.
        invocation_id = _invocation_id_var.get()
        session_id = _session_id_var.get()
        agent_name = _agent_name_var.get()
        if invocation_id:
            payload["invocation_id"] = invocation_id
        if session_id:
            payload["session_id"] = session_id
        if agent_name:
            payload["agent_name"] = agent_name

        # Merge structured `extra={...}` attributes with recursive PII redaction.
        for key, value in record.__dict__.items():
            if key in _STANDARD_RECORD_ATTRS or key.startswith("_"):
                continue
            payload[key] = redact_value({key: value})[key]

        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))

        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(
    *,
    level: str = "INFO",
    log_format: str = "json",
    service_name: str = "cloud-finops-quota-agent",
    service_version: str = "0.1.0",
    environment: str = "local",
    gcp_project_id: str | None = None,
    stream: Any = None,
) -> logging.Logger:
    """Configure the ``finops_agent`` logger hierarchy idempotently."""
    logger = logging.getLogger("finops_agent")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False

    handler = logging.StreamHandler(stream or sys.stdout)
    if log_format.lower() == "json":
        handler.setFormatter(
            StructuredJsonFormatter(
                service_name=service_name,
                service_version=service_version,
                environment=environment,
                gcp_project_id=gcp_project_id,
            )
        )
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))

    logger.handlers.clear()
    logger.addHandler(handler)
    return logger


def get_logger(name: str) -> logging.Logger:
    """Return a child logger under the ``finops_agent`` namespace."""
    if name.startswith("finops_agent"):
        return logging.getLogger(name)
    return logging.getLogger(f"finops_agent.{name}")
