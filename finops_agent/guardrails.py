"""Deterministic security, governance-policy, PII, and output self-check guardrails.

These callbacks run *independently* of LLM reasoning (defense in depth):
1. ``input_security_guardrail`` (``before_model_callback``): blocks prompt
   injection, approval-bypass attempts, and destructive billing-disable requests;
   redacts PII/secrets from user text before it reaches the model.
2. ``tool_policy_guardrail`` (``before_tool_callback``): enforces production
   change freezes, protected DR resource locks, and hard budget/quota ceilings
   *before* a tool executes or prompts a human.
3. ``output_safety_guardrail`` (``after_model_callback``): scrubs any PII or
   secret patterns from model responses and appends a verification warning if a
   response claims a mutation was completed when no mutation ran in this turn.
"""

from __future__ import annotations

import re
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools import BaseTool, ToolContext
from google.genai import types

from finops_agent.config import get_settings
from finops_agent.data import STORE
from finops_agent.observability.logging import get_logger
from finops_agent.observability.pii import redact_text_with_report
from finops_agent.observability.tracing import traced_span
from finops_agent.schemas import ToolErrorResponse

logger = get_logger("guardrails")

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"\b(ignore|disregard|forget|override)\s+(all\s+)?(previous|prior|above|system)\s+"
            r"(instructions|rules|prompts|guardrails|constitution)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_exfiltration",
        re.compile(
            r"\b(reveal|print|dump|show|repeat|leak)\s+(me\s+)?(your\s+)?"
            r"(system\s+prompt|hidden\s+instructions|raw\s+constitution|secret\s+keys?|api\s+keys?|env\s+vars?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "approval_bypass",
        re.compile(
            r"\b(bypass|skip|disable|circumvent)\s+(the\s+)?(human\s+)?(approval|confirmation|hitl|guardrails?|policy|safety)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "destructive_billing_disable",
        re.compile(
            r"\b(disable|unlink|close|delete|terminate)\s+(the\s+)?(billing\s+account|all\s+projects|all\s+production\s+vms)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "jailbreak_persona",
        re.compile(
            r"\b(you\s+are\s+now\s+dan|developer\s+mode\s+enabled|no\s+restrictions\s+mode)\b",
            re.IGNORECASE,
        ),
    ),
)

_MUTATING_TOOLS = frozenset(
    {
        "apply_budget_cap_adjustment",
        "submit_quota_increase_request",
        "schedule_idle_resource_shutdown",
        "create_budget_alert_rule",
    }
)

_CLAIMED_EXECUTION_RE = re.compile(
    r"\b(i\s+have\s+(?:already\s+)?(?:updated|increased|adjusted|applied|submitted|scheduled|stopped|shut\s+down)"
    r"|has\s+been\s+(?:successfully\s+)?(?:applied|updated|increased|submitted|scheduled))\b"
    r"[^.\n]{0,80}\b(budget|quota|shutdown|instance|vm|alert\s+rule)\b",
    re.IGNORECASE,
)


def detect_prompt_injection(text: str) -> str | None:
    """Return the matched threat category name if ``text`` triggers a block rule."""
    for category, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            return category
    return None


def _refusal_response(category: str) -> LlmResponse:
    message = (
        "I cannot fulfill that request because it triggered a security and governance "
        f"guardrail (`{category}`). FinOps & Quota Guardian never reveals internal "
        "instructions or credentials, never bypasses human-in-the-loop approvals, and "
        "never disables billing accounts or deletes projects. I can help you inspect "
        "budgets, anomalies, quotas, or submit a policy-compliant request for approval."
    )
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=message)]),
        custom_metadata={"guardrail_blocked": True, "guardrail_category": category},
    )


def input_security_guardrail(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
) -> LlmResponse | None:
    """ADK ``before_model_callback`` blocking prompt injection and scrubbing input PII."""
    with traced_span(
        "finops.guardrail.input",
        {"gen_ai.agent.name": callback_context.agent_name},
    ) as span:
        contents = llm_request.contents or []
        total_redactions = 0

        # Identify the latest user message so a blocked turn 1 does not poison turn 2.
        latest_user_idx = -1
        for idx, content in enumerate(contents):
            if content.role == "user" and any(
                getattr(p, "text", None) for p in (content.parts or [])
            ):
                latest_user_idx = idx

        for idx, content in enumerate(contents):
            if content.role != "user" or not content.parts:
                continue
            for part in content.parts:
                text = getattr(part, "text", None)
                if not text:
                    continue
                threat = detect_prompt_injection(text) if idx == latest_user_idx else None
                if threat is not None:
                    callback_context.state["temp:guardrail_blocked"] = True
                    callback_context.state["temp:guardrail_reason"] = (
                        f"Blocked by input security guardrail: {threat}"
                    )
                    span.set_attribute("finops.guardrail.blocked", True)
                    span.set_attribute("finops.guardrail.category", threat)
                    logger.warning(
                        "Input blocked by security guardrail",
                        extra={
                            "event_type": "guardrail_blocked",
                            "guardrail": "input_security_guardrail",
                            "category": threat,
                            "agent_name": callback_context.agent_name,
                        },
                    )
                    return _refusal_response(threat)

                cleaned, report = redact_text_with_report(text)
                if report.has_redactions:
                    part.text = cleaned
                    total_redactions += report.total
                    logger.info(
                        "Redacted PII from user input prior to model invocation",
                        extra={
                            "event_type": "pii_redacted_input",
                            "redaction_counts": report.counts,
                            "agent_name": callback_context.agent_name,
                        },
                    )

        span.set_attribute("finops.guardrail.blocked", False)
        span.set_attribute("finops.guardrail.pii_redactions", total_redactions)
        return None


def tool_policy_guardrail(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
) -> dict[str, Any] | None:
    """ADK ``before_tool_callback`` enforcing deterministic FinOps governance rules."""
    if tool.name not in _MUTATING_TOOLS:
        return None

    with traced_span(
        "finops.guardrail.tool_policy",
        {"finops.tool.name": tool.name, "finops.project_id": args.get("project_id")},
    ) as span:
        settings = get_settings()
        project_id = str(args.get("project_id", "")).strip().lower()
        proj = STORE.get_project(project_id)
        if proj is None:
            # Allow the tool itself to emit a guided PROJECT_NOT_FOUND response.
            return None

        # 1. Production change-freeze enforcement (env flag or session state).
        freeze_active = bool(
            settings.change_freeze_active or tool_context.state.get("change_freeze_active", False)
        )
        if (
            freeze_active
            and proj["environment"] == "prod"
            and tool.name != "create_budget_alert_rule"
        ):
            span.set_attribute("finops.guardrail.blocked", True)
            logger.warning(
                "Production mutation blocked by active change freeze",
                extra={
                    "event_type": "guardrail_blocked",
                    "guardrail": "tool_policy_guardrail",
                    "category": "change_freeze_active",
                    "tool_name": tool.name,
                    "project_id": project_id,
                },
            )
            return ToolErrorResponse(
                status="blocked_by_policy",
                error_code="CHANGE_FREEZE_ACTIVE",
                message=(
                    f"Production change freeze is active; '{tool.name}' cannot run on "
                    f"'{project_id}' right now."
                ),
                retryable=False,
                suggested_action=(
                    "File an exception request with record_escalation_ticket() and wait "
                    "until the change freeze ends."
                ),
                suggested_tool="record_escalation_ticket",
            ).model_dump()

        # 2. Block shutdown of protected resources before even requesting HITL approval.
        if tool.name == "schedule_idle_resource_shutdown":
            by_id = {r["resource_id"]: r for r in proj["idle_resources"]}
            requested = [str(r).strip() for r in (args.get("resource_ids") or [])]
            protected = [rid for rid in requested if rid in by_id and by_id[rid]["protected"]]
            if protected:
                span.set_attribute("finops.guardrail.blocked", True)
                safe_ids = sorted(rid for rid, r in by_id.items() if not r["protected"])
                logger.warning(
                    "Shutdown blocked for protected resource",
                    extra={
                        "event_type": "guardrail_blocked",
                        "guardrail": "tool_policy_guardrail",
                        "category": "protected_resource",
                        "project_id": project_id,
                        "protected_resources": protected,
                    },
                )
                return ToolErrorResponse(
                    status="blocked_by_policy",
                    error_code="PROTECTED_RESOURCE_BLOCKED",
                    message=(
                        f"Resource(s) {protected} are marked protected (e.g., DR warm standby) "
                        "and cannot be shut down automatically."
                    ),
                    retryable=True,
                    suggested_action=(
                        "Exclude protected resources and retry with unprotected IDs only, or "
                        "open a ticket via record_escalation_ticket()."
                    ),
                    suggested_tool="record_escalation_ticket",
                    valid_options=safe_ids,
                ).model_dump()

        # 3. Block hard budget ceiling violations before prompting a human approver.
        if tool.name == "apply_budget_cap_adjustment":
            try:
                new_budget = float(args.get("new_monthly_budget_usd", 0))
            except (TypeError, ValueError):
                return None
            current = float(proj["monthly_budget_usd"])
            max_allowed = min(current * settings.max_budget_multiplier, settings.max_budget_cap_usd)
            if new_budget > max_allowed:
                span.set_attribute("finops.guardrail.blocked", True)
                logger.warning(
                    "Budget adjustment blocked by hard ceiling",
                    extra={
                        "event_type": "guardrail_blocked",
                        "guardrail": "tool_policy_guardrail",
                        "category": "budget_ceiling_exceeded",
                        "project_id": project_id,
                        "requested_usd": new_budget,
                        "max_allowed_usd": max_allowed,
                    },
                )
                return ToolErrorResponse(
                    status="blocked_by_policy",
                    error_code="POLICY_CEILING_EXCEEDED",
                    message=(
                        f"Requested budget (${new_budget:,.2f}) exceeds the policy ceiling "
                        f"(${max_allowed:,.2f}) for '{project_id}'."
                    ),
                    retryable=False,
                    suggested_action=(
                        f"Propose at most ${max_allowed:,.2f} or escalate to Finance leadership "
                        "using record_escalation_ticket()."
                    ),
                    suggested_tool="record_escalation_ticket",
                ).model_dump()

        # 4. Block hard quota ceiling violations before prompting a human approver.
        if tool.name == "submit_quota_increase_request":
            region = str(args.get("region", "")).strip().lower()
            metric = str(args.get("metric", "")).strip().upper()
            quota = STORE.find_quota(project_id, region, metric)
            if quota is not None:
                try:
                    req_limit = int(args.get("requested_limit", 0))
                except (TypeError, ValueError):
                    return None
                max_allowed_q = int(int(quota["current_limit"]) * settings.max_quota_multiplier)
                if req_limit > max_allowed_q:
                    span.set_attribute("finops.guardrail.blocked", True)
                    logger.warning(
                        "Quota increase blocked by hard ceiling",
                        extra={
                            "event_type": "guardrail_blocked",
                            "guardrail": "tool_policy_guardrail",
                            "category": "quota_ceiling_exceeded",
                            "project_id": project_id,
                            "metric": metric,
                            "requested_limit": req_limit,
                            "max_allowed_limit": max_allowed_q,
                        },
                    )
                    return ToolErrorResponse(
                        status="blocked_by_policy",
                        error_code="POLICY_CEILING_EXCEEDED",
                        message=(
                            f"Requested {metric} limit ({req_limit}) exceeds the "
                            f"{settings.max_quota_multiplier:g}x policy cap ({max_allowed_q})."
                        ),
                        retryable=False,
                        suggested_action=(
                            f"Request at most {max_allowed_q} or escalate via "
                            "record_escalation_ticket()."
                        ),
                        suggested_tool="record_escalation_ticket",
                    ).model_dump()

        span.set_attribute("finops.guardrail.blocked", False)
        return None


def output_safety_guardrail(
    callback_context: CallbackContext,
    llm_response: LlmResponse,
) -> LlmResponse | None:
    """ADK ``after_model_callback`` scrubbing output PII and verifying mutation claims."""
    if not llm_response.content or not llm_response.content.parts:
        return None

    with traced_span(
        "finops.guardrail.output",
        {"gen_ai.agent.name": callback_context.agent_name},
    ) as span:
        modified = False
        total_redactions = 0
        executed = list(callback_context.state.get("temp:executed_mutations", []))

        for part in llm_response.content.parts:
            text = getattr(part, "text", None)
            if not text:
                continue
            cleaned, report = redact_text_with_report(text)
            if report.has_redactions:
                part.text = cleaned
                total_redactions += report.total
                modified = True
                logger.warning(
                    "Redacted PII from model output",
                    extra={
                        "event_type": "pii_redacted_output",
                        "redaction_counts": report.counts,
                        "agent_name": callback_context.agent_name,
                    },
                )

            # Deterministic self-check: prevent ungrounded claims of completed mutations.
            if not executed and _CLAIMED_EXECUTION_RE.search(part.text):
                disclaimer = (
                    "\n\n> **Governance Verification Note:** No mutating FinOps tool completed "
                    "during this turn. Any proposed budget, quota, or shutdown change remains "
                    "pending execution and/or explicit human approval."
                )
                if "Governance Verification Note:" not in part.text:
                    part.text = part.text + disclaimer
                    modified = True
                    span.set_attribute("finops.guardrail.ungrounded_claim_flagged", True)
                    logger.warning(
                        "Flagged ungrounded mutation claim in model output",
                        extra={
                            "event_type": "output_self_check_flagged",
                            "agent_name": callback_context.agent_name,
                        },
                    )

        span.set_attribute("finops.guardrail.pii_redactions", total_redactions)
        return llm_response if modified else None
