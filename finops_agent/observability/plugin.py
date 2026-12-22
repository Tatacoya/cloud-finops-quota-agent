"""ADK observability plugin capturing intent vs. outcome, OTel spans, and JSON logs."""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins import BasePlugin
from google.adk.tools import BaseTool, ToolContext
from google.genai import types
from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode
from pydantic import BaseModel, Field

from finops_agent.observability.logging import clear_log_context, get_logger, set_log_context
from finops_agent.observability.pii import redact_text, redact_value
from finops_agent.observability.tracing import get_tracer, set_safe_span_attributes

logger = get_logger("observability.plugin")

IntentCategory = Literal[
    "full_audit",
    "budget_adjustment",
    "quota_increase",
    "idle_shutdown",
    "alert_rule_create",
    "escalation_ticket",
    "anomaly_investigation",
    "budget_check",
    "quota_check",
    "idle_check",
    "memory_preference",
    "project_discovery",
    "general_finops",
]

OutcomeStatus = Literal[
    "fulfilled",
    "awaiting_human_approval",
    "rejected_by_human",
    "blocked_by_guardrail",
    "partial",
    "failed",
]

_PROJECT_ID_RE = re.compile(r"\bdemo-[a-z0-9-]+\b")


def classify_intent(user_text: str) -> IntentCategory:
    """Deterministically classify a user's declared FinOps intent for telemetry."""
    lower = user_text.lower()
    if any(
        k in lower
        for k in ("full audit", "complete audit", "executive review", "audit all", "health check")
    ):
        return "full_audit"
    if any(
        k in lower
        for k in (
            "increase budget",
            "raise budget",
            "adjust budget",
            "budget cap",
            "change budget",
            "lower budget",
        )
    ):
        return "budget_adjustment"
    if any(
        k in lower
        for k in ("increase quota", "raise quota", "quota increase", "request quota", "bump quota")
    ):
        return "quota_increase"
    if any(
        k in lower
        for k in ("shut down", "shutdown", "stop vm", "stop instance", "terminate idle", "turn off")
    ):
        return "idle_shutdown"
    if any(
        k in lower for k in ("alert rule", "create alert", "budget alert", "notify at", "set alert")
    ):
        return "alert_rule_create"
    if any(
        k in lower
        for k in ("escalat", "open ticket", "create ticket", "file ticket", "incident ticket")
    ):
        return "escalation_ticket"
    if any(
        k in lower
        for k in ("remember", "preference", "save note", "recall", "last time", "freeze window")
    ):
        return "memory_preference"
    if any(
        k in lower for k in ("anomal", "spike", "root cause", "why did spend", "unexpected cost")
    ):
        return "anomaly_investigation"
    if any(k in lower for k in ("idle", "unused", "rightsize", "waste", "savings")):
        return "idle_check"
    if any(k in lower for k in ("quota", "headroom", "exhaust", "gpu", "cpu limit", "slot")):
        return "quota_check"
    if any(k in lower for k in ("budget", "spend", "burn rate", "forecast", "cost")):
        return "budget_check"
    if any(
        k in lower for k in ("list project", "which project", "monitored project", "all projects")
    ):
        return "project_discovery"
    return "general_finops"


class ToolOutcomeEntry(BaseModel):
    """Single tool call's planned intent vs. observed execution outcome."""

    tool_name: str
    agent_name: str | None = None
    planned_args: dict[str, Any] = Field(default_factory=dict)
    outcome: str
    error_code: str | None = None
    latency_ms: float = 0.0


class IntentOutcomeRecord(BaseModel):
    """End-to-end record comparing a user's declared intent against actual outcome."""

    invocation_id: str
    session_id: str | None = None
    declared_intent: IntentCategory
    target_projects: list[str] = Field(default_factory=list)
    redacted_prompt_preview: str = ""
    actual_outcome: OutcomeStatus
    intent_outcome_aligned: bool
    alignment_reason: str
    agents_invoked: list[str] = Field(default_factory=list)
    models_used: list[str] = Field(default_factory=list)
    tool_outcomes: list[ToolOutcomeEntry] = Field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    total_latency_ms: float = 0.0
    trace_id: str | None = None


@dataclass
class _InvocationTracker:
    invocation_id: str
    session_id: str | None
    declared_intent: IntentCategory
    target_projects: list[str]
    prompt_preview: str
    started_at: float
    root_span: Span | None = None
    agents_invoked: list[str] = field(default_factory=list)
    models_used: list[str] = field(default_factory=list)
    tool_outcomes: list[ToolOutcomeEntry] = field(default_factory=list)
    tool_starts: dict[str, tuple[float, Span | None]] = field(default_factory=dict)
    model_starts: dict[str, tuple[float, Span | None]] = field(default_factory=dict)
    guardrail_blocked: bool = False
    guardrail_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0


def _extract_text(content: types.Content | None) -> str:
    if not content or not content.parts:
        return ""
    return " ".join(part.text for part in content.parts if getattr(part, "text", None)).strip()


def _derive_outcome(tracker: _InvocationTracker) -> tuple[OutcomeStatus, bool, str]:
    """Compute final outcome status and whether it aligns with declared intent."""
    if tracker.guardrail_blocked:
        return (
            "blocked_by_guardrail",
            True,
            tracker.guardrail_reason or "Request safely halted by deterministic guardrail.",
        )

    outcomes = [entry.outcome for entry in tracker.tool_outcomes]
    if "awaiting_human_approval" in outcomes:
        return (
            "awaiting_human_approval",
            True,
            "High-impact mutation paused for explicit human-in-the-loop confirmation.",
        )
    if "rejected_by_human" in outcomes:
        return (
            "rejected_by_human",
            True,
            "Mutation safely cancelled after human reviewer declined approval.",
        )
    if "blocked_by_policy" in outcomes:
        return (
            "blocked_by_guardrail",
            True,
            "Tool invocation blocked by deterministic governance policy.",
        )
    if not outcomes:
        return ("fulfilled", True, "Completed without requiring tool execution.")

    successes = sum(1 for o in outcomes if o == "success")
    errors = sum(1 for o in outcomes if o == "error")
    if errors and successes:
        # Check if the final tool call recovered cleanly after a guided error.
        if outcomes[-1] == "success":
            return ("fulfilled", True, "Recovered from an earlier tool error via guided retry.")
        return ("partial", False, f"{successes} tool call(s) succeeded, {errors} failed.")
    if errors and not successes:
        return ("failed", False, "All invoked tools returned errors.")
    return ("fulfilled", True, f"All {successes} tool call(s) completed successfully.")


class FinOpsObservabilityPlugin(BasePlugin):
    """App-wide ADK plugin providing structured logs, OTel spans, and intent/outcome capture."""

    def __init__(
        self, *, name: str = "finops_observability_plugin", max_history: int = 200
    ) -> None:
        super().__init__(name=name)
        self._active: dict[str, _InvocationTracker] = {}
        self.records: deque[IntentOutcomeRecord] = deque(maxlen=max_history)

    def _get_or_create_tracker(
        self,
        invocation_id: str,
        session_id: str | None = None,
        user_text: str = "",
    ) -> _InvocationTracker:
        tracker = self._active.get(invocation_id)
        if tracker is None:
            redacted_preview = redact_text(user_text)[:200]
            tracker = _InvocationTracker(
                invocation_id=invocation_id,
                session_id=session_id,
                declared_intent=classify_intent(user_text),
                target_projects=sorted(set(_PROJECT_ID_RE.findall(user_text.lower()))),
                prompt_preview=redacted_preview,
                started_at=time.perf_counter(),
            )
            self._active[invocation_id] = tracker
        return tracker

    def mark_guardrail_block(self, invocation_id: str, reason: str) -> None:
        """Record that a guardrail blocked an active invocation."""
        tracker = self._get_or_create_tracker(invocation_id)
        tracker.guardrail_blocked = True
        tracker.guardrail_reason = redact_text(reason)

    async def before_run_callback(
        self, *, invocation_context: InvocationContext
    ) -> types.Content | None:
        inv_id = invocation_context.invocation_id
        sess_id = getattr(invocation_context.session, "id", None)
        user_text = _extract_text(invocation_context.user_content)
        set_log_context(invocation_id=inv_id, session_id=sess_id)

        tracker = self._get_or_create_tracker(inv_id, sess_id, user_text)
        tracer = get_tracer()
        span = tracer.start_span("finops.invocation")
        set_safe_span_attributes(
            span,
            {
                "finops.invocation_id": inv_id,
                "finops.session_id": sess_id,
                "finops.declared_intent": tracker.declared_intent,
                "finops.target_projects": tracker.target_projects,
            },
        )
        tracker.root_span = span

        logger.info(
            "Invocation started",
            extra={
                "event_type": "invocation_intent_captured",
                "declared_intent": tracker.declared_intent,
                "target_projects": tracker.target_projects,
                "prompt_preview": tracker.prompt_preview,
            },
        )
        return None

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        inv_id = callback_context.invocation_id
        agent_name = callback_context.agent_name
        model_name = str(llm_request.model or "unknown")
        set_log_context(invocation_id=inv_id, agent_name=agent_name)

        tracker = self._get_or_create_tracker(inv_id)
        if agent_name and agent_name not in tracker.agents_invoked:
            tracker.agents_invoked.append(agent_name)
        if model_name not in tracker.models_used:
            tracker.models_used.append(model_name)

        parent_ctx = trace.set_span_in_context(tracker.root_span) if tracker.root_span else None
        span = get_tracer().start_span(f"finops.model.{agent_name}", context=parent_ctx)
        set_safe_span_attributes(
            span,
            {
                "gen_ai.system": "gcp.vertex_ai",
                "gen_ai.request.model": model_name,
                "gen_ai.agent.name": agent_name,
                "finops.model_tier": "pro" if "pro" in model_name.lower() else "flash",
            },
        )
        tracker.model_starts[agent_name] = (time.perf_counter(), span)
        return None

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        inv_id = callback_context.invocation_id
        agent_name = callback_context.agent_name
        tracker = self._get_or_create_tracker(inv_id)
        started, span = tracker.model_starts.pop(agent_name, (time.perf_counter(), None))
        latency_ms = round((time.perf_counter() - started) * 1000, 2)

        usage = llm_response.usage_metadata
        in_tok = int(getattr(usage, "prompt_token_count", 0) or 0) if usage else 0
        out_tok = int(getattr(usage, "candidates_token_count", 0) or 0) if usage else 0
        cached_tok = int(getattr(usage, "cached_content_token_count", 0) or 0) if usage else 0
        tracker.input_tokens += in_tok
        tracker.output_tokens += out_tok
        tracker.cached_tokens += cached_tok

        if span is not None:
            set_safe_span_attributes(
                span,
                {
                    "gen_ai.usage.input_tokens": in_tok,
                    "gen_ai.usage.output_tokens": out_tok,
                    "gen_ai.usage.cached_tokens": cached_tok,
                    "finops.latency_ms": latency_ms,
                },
            )
            if llm_response.error_code:
                span.set_status(Status(StatusCode.ERROR, str(llm_response.error_code)))
            else:
                span.set_status(Status(StatusCode.OK))
            span.end()

        logger.info(
            "Model call completed",
            extra={
                "event_type": "model_call_completed",
                "agent_name": agent_name,
                "latency_ms": latency_ms,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cached_tokens": cached_tok,
                "error_code": llm_response.error_code,
            },
        )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        inv_id = tool_context.invocation_id
        call_key = tool_context.function_call_id or f"{tool.name}:{len(tool_args)}"
        tracker = self._get_or_create_tracker(inv_id)
        parent_ctx = trace.set_span_in_context(tracker.root_span) if tracker.root_span else None
        span = get_tracer().start_span(f"finops.tool.{tool.name}", context=parent_ctx)
        safe_args = redact_value(tool_args)
        set_safe_span_attributes(
            span,
            {
                "finops.tool.name": tool.name,
                "gen_ai.agent.name": tool_context.agent_name,
                "finops.tool.project_id": safe_args.get("project_id")
                if isinstance(safe_args, dict)
                else None,
            },
        )
        tracker.tool_starts[call_key] = (time.perf_counter(), span)
        logger.info(
            "Tool invocation planned",
            extra={
                "event_type": "tool_intent",
                "tool_name": tool.name,
                "agent_name": tool_context.agent_name,
                "planned_args": safe_args,
            },
        )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        inv_id = tool_context.invocation_id
        call_key = tool_context.function_call_id or f"{tool.name}:{len(tool_args)}"
        tracker = self._get_or_create_tracker(inv_id)
        started, span = tracker.tool_starts.pop(call_key, (time.perf_counter(), None))
        latency_ms = round((time.perf_counter() - started) * 1000, 2)

        outcome = "success"
        error_code: str | None = None
        if isinstance(result, dict):
            status = str(result.get("status", "")).lower()
            error_code = result.get("error_code")
            if status in {
                "error",
                "blocked_by_policy",
                "awaiting_human_approval",
                "rejected_by_human",
            }:
                outcome = status
            elif "error" in result and "confirmation" in str(result.get("error", "")).lower():
                outcome = "awaiting_human_approval"
            elif "error" in result:
                outcome = "error"
                error_code = error_code or "TOOL_ERROR"

        entry = ToolOutcomeEntry(
            tool_name=tool.name,
            agent_name=tool_context.agent_name,
            planned_args=redact_value(tool_args) if isinstance(tool_args, dict) else {},
            outcome=outcome,
            error_code=error_code,
            latency_ms=latency_ms,
        )
        tracker.tool_outcomes.append(entry)

        if span is not None:
            set_safe_span_attributes(
                span,
                {
                    "finops.tool.outcome": outcome,
                    "finops.tool.error_code": error_code,
                    "finops.hitl_required": outcome == "awaiting_human_approval",
                    "finops.latency_ms": latency_ms,
                },
            )
            if outcome == "error":
                span.set_status(Status(StatusCode.ERROR, error_code or "tool_error"))
            else:
                span.set_status(Status(StatusCode.OK))
            span.end()

        logger.info(
            "Tool invocation completed",
            extra={
                "event_type": "tool_outcome",
                "tool_name": tool.name,
                "outcome": outcome,
                "error_code": error_code,
                "latency_ms": latency_ms,
            },
        )
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        inv_id = tool_context.invocation_id
        call_key = tool_context.function_call_id or f"{tool.name}:{len(tool_args)}"
        tracker = self._get_or_create_tracker(inv_id)
        started, span = tracker.tool_starts.pop(call_key, (time.perf_counter(), None))
        latency_ms = round((time.perf_counter() - started) * 1000, 2)

        tracker.tool_outcomes.append(
            ToolOutcomeEntry(
                tool_name=tool.name,
                agent_name=tool_context.agent_name,
                planned_args=redact_value(tool_args) if isinstance(tool_args, dict) else {},
                outcome="error",
                error_code=type(error).__name__,
                latency_ms=latency_ms,
            )
        )
        if span is not None:
            span.set_status(Status(StatusCode.ERROR, type(error).__name__))
            span.end()

        logger.error(
            "Unhandled tool exception converted to guided error",
            extra={
                "event_type": "tool_exception",
                "tool_name": tool.name,
                "error_type": type(error).__name__,
                "error_message": redact_text(str(error)),
                "latency_ms": latency_ms,
            },
        )
        return {
            "status": "error",
            "error_code": "UNEXPECTED_TOOL_FAILURE",
            "message": f"Tool '{tool.name}' encountered an unexpected {type(error).__name__}.",
            "retryable": True,
            "suggested_action": (
                "Verify argument types and project identifiers with list_monitored_projects(), "
                "then retry once. If the issue persists, file a ticket with record_escalation_ticket()."
            ),
            "suggested_tool": "list_monitored_projects",
        }

    async def after_agent_callback(
        self, *, agent: BaseAgent, callback_context: CallbackContext
    ) -> types.Content | None:
        tracker = self._active.get(callback_context.invocation_id)
        if tracker and agent.name not in tracker.agents_invoked:
            tracker.agents_invoked.append(agent.name)
        return None

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        inv_id = invocation_context.invocation_id
        tracker = self._active.pop(inv_id, None)
        if tracker is None:
            clear_log_context()
            return

        # Close any orphaned child spans (e.g., if a guardrail short-circuited a model call).
        for _, span in list(tracker.model_starts.values()) + list(tracker.tool_starts.values()):
            if span is not None:
                span.end()

        # Respect guardrail flag persisted in session state if set by agent-level callbacks.
        state = getattr(invocation_context.session, "state", {}) or {}
        if state.get("temp:guardrail_blocked"):
            tracker.guardrail_blocked = True
            tracker.guardrail_reason = str(
                state.get("temp:guardrail_reason", "Blocked by guardrail.")
            )

        actual_outcome, aligned, reason = _derive_outcome(tracker)
        total_latency_ms = round((time.perf_counter() - tracker.started_at) * 1000, 2)

        trace_id_hex: str | None = None
        if tracker.root_span is not None:
            span_ctx = tracker.root_span.get_span_context()
            if span_ctx and span_ctx.is_valid:
                trace_id_hex = f"{span_ctx.trace_id:032x}"
            set_safe_span_attributes(
                tracker.root_span,
                {
                    "finops.actual_outcome": actual_outcome,
                    "finops.intent_outcome_aligned": aligned,
                    "finops.alignment_reason": reason,
                    "finops.tool_calls_count": len(tracker.tool_outcomes),
                    "gen_ai.usage.input_tokens": tracker.input_tokens,
                    "gen_ai.usage.output_tokens": tracker.output_tokens,
                    "gen_ai.usage.cached_tokens": tracker.cached_tokens,
                    "finops.latency_ms": total_latency_ms,
                },
            )
            tracker.root_span.set_status(
                Status(StatusCode.ERROR, reason)
                if actual_outcome == "failed"
                else Status(StatusCode.OK)
            )
            tracker.root_span.end()

        record = IntentOutcomeRecord(
            invocation_id=inv_id,
            session_id=tracker.session_id,
            declared_intent=tracker.declared_intent,
            target_projects=tracker.target_projects,
            redacted_prompt_preview=tracker.prompt_preview,
            actual_outcome=actual_outcome,
            intent_outcome_aligned=aligned,
            alignment_reason=reason,
            agents_invoked=tracker.agents_invoked,
            models_used=tracker.models_used,
            tool_outcomes=tracker.tool_outcomes,
            input_tokens=tracker.input_tokens,
            output_tokens=tracker.output_tokens,
            cached_tokens=tracker.cached_tokens,
            total_latency_ms=total_latency_ms,
            trace_id=trace_id_hex,
        )
        self.records.append(record)

        logger.info(
            "Invocation intent vs. outcome summary",
            extra={
                "event_type": "intent_outcome_summary",
                "intent_outcome": record.model_dump(),
            },
        )
        clear_log_context()
