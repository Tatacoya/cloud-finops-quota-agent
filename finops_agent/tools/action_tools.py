"""Mutating FinOps & quota tools protected by HITL confirmation and policy gates.

All state changes operate strictly against the local synthetic store (never real
cloud billing accounts) and mark ``simulated=True`` in their structured output.
"""

from __future__ import annotations

from typing import Any

from google.adk.tools import FunctionTool, ToolContext
from pydantic import ValidationError

from finops_agent.config import get_settings
from finops_agent.data import STORE, VALID_REGIONS
from finops_agent.observability.logging import get_logger
from finops_agent.observability.pii import redact_text_with_report
from finops_agent.observability.tracing import traced_span
from finops_agent.schemas import (
    ApplyBudgetCapInput,
    ApplyBudgetCapOutput,
    CreateBudgetAlertInput,
    CreateBudgetAlertOutput,
    EscalationTicketInput,
    EscalationTicketOutput,
    PlanReviewOutput,
    ScheduleShutdownInput,
    ScheduleShutdownOutput,
    SubmitQuotaIncreaseInput,
    SubmitQuotaIncreaseOutput,
    ToolErrorResponse,
)
from finops_agent.tools.read_tools import _project_not_found_error, _validation_error

logger = get_logger("tools.actions")


def _record_mutation(tool_context: ToolContext | None, action_label: str) -> None:
    """Record a completed mutation in invocation-scoped state for output self-checks."""
    if tool_context is None:
        return
    executed = list(tool_context.state.get("temp:executed_mutations", []))
    executed.append(action_label)
    tool_context.state["temp:executed_mutations"] = executed


# --- Dynamic Human-in-the-Loop (HITL) Confirmation Predicates ---


def requires_alert_approval(
    project_id: str = "",
    threshold_percent: int = 80,
    channel: str = "finops-slack",
    **_kwargs: Any,
) -> bool:
    """Require human approval when paging on-call or setting aggressive prod alerts."""
    proj = STORE.get_project(str(project_id).strip().lower())
    is_prod = bool(proj and proj["environment"] == "prod")
    return channel == "pager-oncall" or (is_prod and int(threshold_percent) < 50)


def requires_quota_approval(
    project_id: str = "",
    region: str = "",
    metric: str = "",
    requested_limit: int = 0,
    **_kwargs: Any,
) -> bool:
    """Require human approval for prod quotas, GPU quotas, or increases above 25%."""
    pid = str(project_id).strip().lower()
    proj = STORE.get_project(pid)
    if proj is None:
        # Let the tool return a guided PROJECT_NOT_FOUND error without prompting a human.
        return False
    if proj["environment"] == "prod":
        return True
    if "GPU" in str(metric).upper():
        return True
    quota = STORE.find_quota(pid, str(region).strip().lower(), str(metric).strip())
    if quota is None or int(quota["current_limit"]) <= 0:
        return False
    current = int(quota["current_limit"])
    try:
        req = int(requested_limit)
    except (TypeError, ValueError):
        return False
    if req <= current:
        # Invalid request: let the tool return a guided error instead of pausing for HITL.
        return False
    increase_pct = ((req - current) / current) * 100.0
    return increase_pct > get_settings().auto_approve_quota_pct


def requires_shutdown_approval(
    project_id: str = "",
    resource_ids: list[str] | None = None,
    **_kwargs: Any,
) -> bool:
    """Require human approval for prod/staging shutdowns or multi-resource batches."""
    pid = str(project_id).strip().lower()
    proj = STORE.get_project(pid)
    if proj is None:
        return False
    ids = list(resource_ids or [])
    # Protected resources are blocked by policy guardrails; still require approval if mixed.
    if proj["environment"] in {"prod", "staging"}:
        return True
    return len(ids) > 1


# --- Mutating Tool Implementations ---


def create_budget_alert_rule(
    project_id: str,
    threshold_percent: int,
    basis: str = "actual",
    channel: str = "finops-slack",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Create an idempotent budget alert notification rule for a monitored project.

    Use this tool to add proactive spend alerts (e.g., 70%, 85%, 110% forecasted).
    This tool NEVER disables billing. Routing to ``"pager-oncall"`` or setting a
    threshold below 50% on a ``prod`` project triggers a Human-in-the-Loop (HITL)
    confirmation stop before creation.

    Side effects: Adds a synthetic alert rule (idempotent on project/threshold/basis/channel).

    Args:
        project_id: Exact lowercase project identifier (e.g., ``"demo-checkout-prod"``).
        threshold_percent: Integer percentage of monthly budget (10 to 200).
        basis: ``"actual"`` (MTD spend) or ``"forecasted"`` (month-end projection).
        channel: Pre-registered channel alias: ``"finops-slack"``, ``"pager-oncall"``,
            or ``"email-digest"`` (never pass raw personal email addresses).

    Returns:
        JSON dict matching ``CreateBudgetAlertOutput`` with ``rule_id`` and
        ``already_existed``. Returns ``ToolErrorResponse`` on invalid input or
        unknown ``project_id``.
    """
    with traced_span(
        "finops.action.create_budget_alert_rule",
        {"finops.project_id": project_id, "finops.threshold_pct": threshold_percent},
    ):
        try:
            parsed = CreateBudgetAlertInput(
                project_id=project_id.strip().lower(),
                threshold_percent=threshold_percent,
                basis=basis,  # type: ignore[arg-type]
                channel=channel,  # type: ignore[arg-type]
            )
        except ValidationError as exc:
            return _validation_error(
                exc,
                {
                    "project_id": "demo-checkout-prod",
                    "threshold_percent": 85,
                    "basis": "forecasted",
                    "channel": "finops-slack",
                },
            )

        proj = STORE.get_project(parsed.project_id)
        if proj is None:
            return _project_not_found_error(parsed.project_id)

        dedup_key = (
            f"{parsed.project_id}:{parsed.threshold_percent}:{parsed.basis}:{parsed.channel}"
        )
        existing = STORE.alert_rules.get(dedup_key)
        if existing is not None:
            return CreateBudgetAlertOutput(**{**existing, "already_existed": True}).model_dump()

        rule_id = STORE.next_id("ALRT")
        record = {
            "rule_id": rule_id,
            "project_id": parsed.project_id,
            "threshold_percent": parsed.threshold_percent,
            "basis": parsed.basis,
            "channel": parsed.channel,
        }
        STORE.alert_rules[dedup_key] = record
        if parsed.threshold_percent not in proj["alert_thresholds_pct"]:
            proj["alert_thresholds_pct"].append(parsed.threshold_percent)
            proj["alert_thresholds_pct"].sort()

        _record_mutation(tool_context, f"create_budget_alert_rule:{rule_id}")
        return CreateBudgetAlertOutput(**record, already_existed=False).model_dump()


def submit_quota_increase_request(
    project_id: str,
    region: str,
    metric: str,
    requested_limit: int,
    business_justification: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Submit a simulated regional quota increase request (HITL-gated for high risk).

    Always call ``check_regional_quota_utilization`` first to verify the current
    limit and metric name. Requires explicit Human-in-the-Loop (HITL) approval
    via ADK ``require_confirmation`` whenever the project is ``prod``, the metric
    involves GPUs, or the increase exceeds 25% of the current limit. Requests
    above 3x the current limit are blocked by governance policy and must be
    escalated via ``record_escalation_ticket``.

    Side effects: Appends a simulated quota request record (does not call live GCP).

    Args:
        project_id: Exact lowercase project identifier (e.g., ``"demo-checkout-prod"``).
        region: Target region (e.g., ``"us-central1"``, ``"us-east1"``, ``"global"``).
        metric: Exact quota metric name (e.g., ``"CPUS"``, ``"NVIDIA_L4_GPUS"``,
            ``"BIGQUERY_SLOTS"``).
        requested_limit: Desired new limit (must be strictly greater than current limit
            and at most ``3x`` the current limit).
        business_justification: 15-500 char explanation of demand driver and timeframe.

    Returns:
        JSON dict matching ``SubmitQuotaIncreaseOutput`` with ``request_id``,
        ``previous_limit``, ``requested_limit``, ``increase_pct``, and ``approval_mode``.

        Error codes: ``INVALID_INPUT_SCHEMA``, ``PROJECT_NOT_FOUND``, ``INVALID_REGION``,
        ``QUOTA_METRIC_NOT_FOUND``, ``QUOTA_INCREASE_BELOW_CURRENT``,
        ``POLICY_CEILING_EXCEEDED``.
    """
    with traced_span(
        "finops.action.submit_quota_increase_request",
        {"finops.project_id": project_id, "finops.region": region, "finops.metric": metric},
    ):
        try:
            parsed = SubmitQuotaIncreaseInput(
                project_id=project_id.strip().lower(),
                region=region.strip().lower(),
                metric=metric.strip().upper(),
                requested_limit=requested_limit,
                business_justification=business_justification.strip(),
            )
        except ValidationError as exc:
            return _validation_error(
                exc,
                {
                    "project_id": "demo-checkout-prod",
                    "region": "us-central1",
                    "metric": "CPUS",
                    "requested_limit": 650,
                    "business_justification": "Provide 30% headroom ahead of seasonal traffic peak.",
                },
            )

        proj = STORE.get_project(parsed.project_id)
        if proj is None:
            return _project_not_found_error(parsed.project_id)

        if parsed.region not in VALID_REGIONS:
            return ToolErrorResponse(
                error_code="INVALID_REGION",
                message=f"Region '{parsed.region}' is not valid.",
                retryable=True,
                suggested_action="Call check_regional_quota_utilization() to confirm region and metric.",
                suggested_tool="check_regional_quota_utilization",
                valid_options=list(VALID_REGIONS),
                example_args={"project_id": parsed.project_id, "region": "us-central1"},
            ).model_dump()

        quota = STORE.find_quota(parsed.project_id, parsed.region, parsed.metric)
        if quota is None:
            available = sorted({f"{q['region']}:{q['metric']}" for q in proj["quotas"]})
            return ToolErrorResponse(
                error_code="QUOTA_METRIC_NOT_FOUND",
                message=(
                    f"Metric '{parsed.metric}' is not tracked in region '{parsed.region}' "
                    f"for project '{parsed.project_id}'."
                ),
                retryable=True,
                suggested_action="Pick a valid 'region:metric' pair from valid_options and retry.",
                suggested_tool="check_regional_quota_utilization",
                valid_options=available,
                example_args={"project_id": parsed.project_id},
            ).model_dump()

        current = int(quota["current_limit"])
        if parsed.requested_limit <= current:
            return ToolErrorResponse(
                error_code="QUOTA_INCREASE_BELOW_CURRENT",
                message=(
                    f"Requested limit ({parsed.requested_limit}) must be strictly greater "
                    f"than current limit ({current})."
                ),
                retryable=True,
                suggested_action=f"Retry with requested_limit > {current} (e.g., {int(current * 1.3)}).",
                suggested_tool="submit_quota_increase_request",
                example_args={
                    "project_id": parsed.project_id,
                    "region": parsed.region,
                    "metric": parsed.metric,
                    "requested_limit": int(current * 1.3),
                    "business_justification": parsed.business_justification,
                },
            ).model_dump()

        settings = get_settings()
        max_allowed = int(current * settings.max_quota_multiplier)
        if parsed.requested_limit > max_allowed:
            return ToolErrorResponse(
                status="blocked_by_policy",
                error_code="POLICY_CEILING_EXCEEDED",
                message=(
                    f"Requested limit ({parsed.requested_limit}) exceeds the "
                    f"{settings.max_quota_multiplier:g}x single-request policy cap ({max_allowed})."
                ),
                retryable=False,
                suggested_action=(
                    f"Request at most {max_allowed} now, or open an executive capacity ticket "
                    "using record_escalation_ticket()."
                ),
                suggested_tool="record_escalation_ticket",
                example_args={
                    "project_id": parsed.project_id,
                    "severity": "high",
                    "title": f"Executive review: {parsed.metric} quota above {max_allowed}",
                    "summary": f"Requested {parsed.requested_limit} in {parsed.region} (current {current}).",
                },
            ).model_dump()

        increase_pct = round(((parsed.requested_limit - current) / current) * 100.0, 2)
        needed_hitl = requires_quota_approval(
            project_id=parsed.project_id,
            region=parsed.region,
            metric=parsed.metric,
            requested_limit=parsed.requested_limit,
        )
        redacted_reason, _ = redact_text_with_report(parsed.business_justification)
        req_id = STORE.next_id("QIR")
        STORE.quota_requests.append(
            {
                "request_id": req_id,
                "project_id": parsed.project_id,
                "region": parsed.region,
                "metric": parsed.metric,
                "previous_limit": current,
                "requested_limit": parsed.requested_limit,
                "increase_pct": increase_pct,
                "business_justification": redacted_reason,
            }
        )
        _record_mutation(tool_context, f"submit_quota_increase_request:{req_id}")
        return SubmitQuotaIncreaseOutput(
            request_id=req_id,
            project_id=parsed.project_id,
            region=parsed.region,
            metric=parsed.metric,
            previous_limit=current,
            requested_limit=parsed.requested_limit,
            increase_pct=increase_pct,
            approval_mode="human_approved" if needed_hitl else "auto_approved_low_risk",
        ).model_dump()


def apply_budget_cap_adjustment(
    project_id: str,
    new_monthly_budget_usd: float,
    reason: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Adjust a project's monthly budget cap in USD (ALWAYS requires human approval).

    Use this tool only after checking ``get_project_budget_status`` and
    ``detect_cost_anomalies`` so spend anomalies are addressed rather than blindly
    masked by a higher budget. Unconditionally gated by ADK Human-in-the-Loop
    ``require_confirmation=True``. Hard policy caps forbid raising a budget above
    ``2x`` the current budget or above ``$100,000`` USD in a single change.

    Side effects: Updates the project's simulated monthly budget cap.

    Args:
        project_id: Exact lowercase project identifier (e.g., ``"demo-analytics-prod"``).
        new_monthly_budget_usd: New monthly budget limit in USD (must be > 0).
        reason: 15-500 char justification citing cost center and demand context.

    Returns:
        JSON dict matching ``ApplyBudgetCapOutput`` with ``change_id``,
        ``previous_monthly_budget_usd``, ``new_monthly_budget_usd``, ``delta_usd``,
        and ``delta_pct``.

        Error codes: ``INVALID_INPUT_SCHEMA``, ``PROJECT_NOT_FOUND``,
        ``POLICY_CEILING_EXCEEDED``, ``NO_OP_BUDGET_CHANGE``.
    """
    with traced_span(
        "finops.action.apply_budget_cap_adjustment",
        {"finops.project_id": project_id, "finops.new_budget_usd": new_monthly_budget_usd},
    ):
        try:
            parsed = ApplyBudgetCapInput(
                project_id=project_id.strip().lower(),
                new_monthly_budget_usd=new_monthly_budget_usd,
                reason=reason.strip(),
            )
        except ValidationError as exc:
            return _validation_error(
                exc,
                {
                    "project_id": "demo-analytics-prod",
                    "new_monthly_budget_usd": 32000.0,
                    "reason": "Temporary Q4 buffer while BigQuery partition filter fix rolls out.",
                },
            )

        proj = STORE.get_project(parsed.project_id)
        if proj is None:
            return _project_not_found_error(parsed.project_id)

        current = float(proj["monthly_budget_usd"])
        if round(parsed.new_monthly_budget_usd, 2) == round(current, 2):
            return ToolErrorResponse(
                error_code="NO_OP_BUDGET_CHANGE",
                message=f"Project '{parsed.project_id}' already has a monthly budget of ${current:,.2f}.",
                retryable=False,
                suggested_action="Inform the user no change is needed, or confirm a different target amount.",
            ).model_dump()

        settings = get_settings()
        max_allowed = min(current * settings.max_budget_multiplier, settings.max_budget_cap_usd)
        if parsed.new_monthly_budget_usd > max_allowed:
            return ToolErrorResponse(
                status="blocked_by_policy",
                error_code="POLICY_CEILING_EXCEEDED",
                message=(
                    f"Requested budget (${parsed.new_monthly_budget_usd:,.2f}) exceeds the "
                    f"policy ceiling (${max_allowed:,.2f}; max {settings.max_budget_multiplier:g}x "
                    f"current and ${settings.max_budget_cap_usd:,.2f} hard cap)."
                ),
                retryable=False,
                suggested_action=(
                    "Escalate to Finance leadership via record_escalation_ticket(), or propose "
                    f"an adjustment at or below ${max_allowed:,.2f}."
                ),
                suggested_tool="record_escalation_ticket",
            ).model_dump()

        delta = round(parsed.new_monthly_budget_usd - current, 2)
        delta_pct = round((delta / current) * 100.0, 2)
        redacted_reason, _ = redact_text_with_report(parsed.reason)
        change_id = STORE.next_id("BDG")
        proj["monthly_budget_usd"] = round(parsed.new_monthly_budget_usd, 2)
        STORE.budget_changes.append(
            {
                "change_id": change_id,
                "project_id": parsed.project_id,
                "previous_monthly_budget_usd": current,
                "new_monthly_budget_usd": proj["monthly_budget_usd"],
                "reason": redacted_reason,
            }
        )
        _record_mutation(tool_context, f"apply_budget_cap_adjustment:{change_id}")
        return ApplyBudgetCapOutput(
            change_id=change_id,
            project_id=parsed.project_id,
            previous_monthly_budget_usd=current,
            new_monthly_budget_usd=proj["monthly_budget_usd"],
            delta_usd=delta,
            delta_pct=delta_pct,
        ).model_dump()


def schedule_idle_resource_shutdown(
    project_id: str,
    resource_ids: list[str],
    reason: str,
    maintenance_window_utc: str = "03:00-04:00 UTC",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Schedule a graceful stop for verified idle compute resources (HITL-gated).

    Always call ``list_idle_compute_resources`` first. Protected resources (such
    as disaster-recovery warm standbys) are strictly blocked with
    ``PROTECTED_RESOURCE_BLOCKED``. Requires Human-in-the-Loop (HITL) approval
    for any ``prod`` or ``staging`` project, or whenever stopping more than one
    resource at once.

    Side effects: Records a simulated shutdown schedule (never deletes disks/data).

    Args:
        project_id: Exact lowercase project identifier (e.g., ``"demo-ml-staging"``).
        resource_ids: List of 1-10 exact idle ``resource_id`` values to stop.
        reason: 10-400 char justification referencing idle duration/utilization.
        maintenance_window_utc: UTC window string (default ``"03:00-04:00 UTC"``).

    Returns:
        JSON dict matching ``ScheduleShutdownOutput`` with ``schedule_id`` and
        ``estimated_monthly_savings_usd``.

        Error codes: ``INVALID_INPUT_SCHEMA``, ``PROJECT_NOT_FOUND``,
        ``RESOURCE_NOT_FOUND``, ``PROTECTED_RESOURCE_BLOCKED``.
    """
    with traced_span(
        "finops.action.schedule_idle_resource_shutdown",
        {"finops.project_id": project_id, "finops.resource_count": len(resource_ids or [])},
    ):
        try:
            parsed = ScheduleShutdownInput(
                project_id=project_id.strip().lower(),
                resource_ids=[r.strip() for r in resource_ids],
                maintenance_window_utc=maintenance_window_utc.strip(),
                reason=reason.strip(),
            )
        except ValidationError as exc:
            return _validation_error(
                exc,
                {
                    "project_id": "demo-storefront-dev",
                    "resource_ids": ["vm-dev-sandbox-07"],
                    "reason": "Idle for 15 days at 0.3% average CPU.",
                },
            )

        proj = STORE.get_project(parsed.project_id)
        if proj is None:
            return _project_not_found_error(parsed.project_id)

        by_id = {r["resource_id"]: r for r in proj["idle_resources"]}
        missing = [rid for rid in parsed.resource_ids if rid not in by_id]
        if missing:
            return ToolErrorResponse(
                error_code="RESOURCE_NOT_FOUND",
                message=f"Unknown idle resource ID(s) for '{parsed.project_id}': {missing}.",
                retryable=True,
                suggested_action="Call list_idle_compute_resources() and retry with valid IDs.",
                suggested_tool="list_idle_compute_resources",
                valid_options=sorted(by_id.keys()),
                example_args={"project_id": parsed.project_id},
            ).model_dump()

        protected = [rid for rid in parsed.resource_ids if by_id[rid]["protected"]]
        if protected:
            reasons = {rid: by_id[rid]["protection_reason"] for rid in protected}
            safe_ids = sorted(rid for rid, r in by_id.items() if not r["protected"])
            return ToolErrorResponse(
                status="blocked_by_policy",
                error_code="PROTECTED_RESOURCE_BLOCKED",
                message=f"Cannot stop protected resource(s): {reasons}.",
                retryable=True,
                suggested_action=(
                    "Remove the protected resource(s) and retry only with unprotected IDs, "
                    "or escalate via record_escalation_ticket() for an architecture review."
                ),
                suggested_tool="record_escalation_ticket",
                valid_options=safe_ids,
            ).model_dump()

        unique_ids = list(dict.fromkeys(parsed.resource_ids))
        savings = round(
            sum(float(by_id[rid]["estimated_monthly_savings_usd"]) for rid in unique_ids), 2
        )
        needed_hitl = requires_shutdown_approval(
            project_id=parsed.project_id, resource_ids=unique_ids
        )
        schedule_id = STORE.next_id("STOP")
        STORE.shutdown_schedules.append(
            {
                "schedule_id": schedule_id,
                "project_id": parsed.project_id,
                "resource_ids": unique_ids,
                "maintenance_window_utc": parsed.maintenance_window_utc,
                "estimated_monthly_savings_usd": savings,
            }
        )
        _record_mutation(tool_context, f"schedule_idle_resource_shutdown:{schedule_id}")
        return ScheduleShutdownOutput(
            schedule_id=schedule_id,
            project_id=parsed.project_id,
            scheduled_resource_ids=unique_ids,
            maintenance_window_utc=parsed.maintenance_window_utc,
            estimated_monthly_savings_usd=savings,
            approval_mode="human_approved" if needed_hitl else "auto_approved_dev",
        ).model_dump()


def record_escalation_ticket(
    project_id: str,
    severity: str,
    title: str,
    summary: str,
    idempotency_key: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Create a PII-redacted, idempotent FinOps/SRE escalation ticket (simulated).

    Use this tool when a request exceeds hard governance ceilings (e.g., budget > 2x
    or > $100k, quota > 3x), when a protected resource needs owner review, during a
    change freeze, or for critical spend anomalies needing engineering follow-up.
    Automatically scrubs emails, phone numbers, SSNs, payment cards, IPs, and
    credentials from ``title`` and ``summary`` before storing. Checks Google Cloud
    Secret Manager (via ``SecretProvider``) to report whether the outbound webhook
    signing secret is configured without ever exposing its value.

    Side effects: Creates (or deduplicates) a simulated escalation ticket.

    Args:
        project_id: Exact lowercase project identifier.
        severity: One of ``"low"``, ``"medium"``, ``"high"``, or ``"critical"``.
        title: Concise 5-140 char ticket title.
        summary: 15-1000 char description of findings, impact, and requested decision.
        idempotency_key: Optional caller-supplied key to prevent duplicate tickets on retry.

    Returns:
        JSON dict matching ``EscalationTicketOutput`` with ``ticket_id``,
        ``redacted_summary``, ``pii_redactions_applied``, ``webhook_secret_configured``,
        and ``deduplicated``.
    """
    with traced_span(
        "finops.action.record_escalation_ticket",
        {"finops.project_id": project_id, "finops.severity": severity},
    ):
        try:
            parsed = EscalationTicketInput(
                project_id=project_id.strip().lower(),
                severity=severity.strip().lower(),  # type: ignore[arg-type]
                title=title.strip(),
                summary=summary.strip(),
                idempotency_key=idempotency_key.strip() if idempotency_key else None,
            )
        except ValidationError as exc:
            return _validation_error(
                exc,
                {
                    "project_id": "demo-analytics-prod",
                    "severity": "critical",
                    "title": "BigQuery unpartitioned scan spike",
                    "summary": "Daily spend rose from $420 to $1,360 on events_raw; request owner review.",
                },
            )

        if STORE.get_project(parsed.project_id) is None:
            return _project_not_found_error(parsed.project_id)

        if parsed.idempotency_key and parsed.idempotency_key in STORE.ticket_idempotency:
            existing_id = STORE.ticket_idempotency[parsed.idempotency_key]
            existing = STORE.tickets[existing_id]
            return EscalationTicketOutput(**{**existing, "deduplicated": True}).model_dump()

        clean_title, title_report = redact_text_with_report(parsed.title)
        clean_summary, summary_report = redact_text_with_report(parsed.summary)
        redactions = title_report.total + summary_report.total

        settings = get_settings()
        webhook_secret = settings.build_secret_provider().get_secret(
            secret_id=settings.webhook_token_secret_id,
            env_var="FINOPS_ALERT_WEBHOOK_TOKEN",
            required=False,
        )

        ticket_id = STORE.next_id("FIN")
        record = {
            "ticket_id": ticket_id,
            "project_id": parsed.project_id,
            "severity": parsed.severity,
            "title": clean_title,
            "redacted_summary": clean_summary,
            "pii_redactions_applied": redactions,
            "webhook_secret_configured": webhook_secret is not None,
        }
        STORE.tickets[ticket_id] = record
        if parsed.idempotency_key:
            STORE.ticket_idempotency[parsed.idempotency_key] = ticket_id

        _record_mutation(tool_context, f"record_escalation_ticket:{ticket_id}")
        logger.info(
            "Escalation ticket recorded",
            extra={
                "event_type": "escalation_ticket_created",
                "ticket_id": ticket_id,
                "project_id": parsed.project_id,
                "severity": parsed.severity,
                "pii_redactions_applied": redactions,
                "webhook_secret_configured": webhook_secret is not None,
            },
        )
        return EscalationTicketOutput(**record, deduplicated=False).model_dump()


def approve_remediation_plan(
    quality_score: int,
    notes: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Exit the self-evaluation review loop once a remediation plan passes all checks.

    Reserved exclusively for ``governance_critic_agent`` inside the audit
    ``LoopAgent``. Call ONLY when the drafted remediation plan is numerically
    grounded in tool outputs, respects all policy caps, excludes protected
    resources from shutdown, and explicitly flags every action requiring HITL
    human approval.

    Side effects: Sets ``tool_context.actions.escalate = True`` to terminate the loop.

    Args:
        quality_score: Overall quality score from 1 to 5 (must be >= 4 to approve).
        notes: Brief justification summarizing why the plan passed governance review.

    Returns:
        JSON dict matching ``PlanReviewOutput`` or a guided ``ToolErrorResponse``
        if ``quality_score < 4``.
    """
    if (
        isinstance(quality_score, bool)
        or not isinstance(quality_score, int)
        or quality_score < 4
        or quality_score > 5
    ):
        return ToolErrorResponse(
            error_code="QUALITY_SCORE_BELOW_THRESHOLD",
            message=f"Cannot approve plan with quality_score={quality_score}; requires 4 or 5.",
            retryable=True,
            suggested_action=(
                "Do not call approve_remediation_plan yet. Return concise NEEDS_REVISION "
                "feedback listing the exact gaps for optimization_strategist_agent to fix."
            ),
        ).model_dump()

    if tool_context is not None:
        tool_context.state["plan_approved"] = True
        tool_context.state["plan_quality_score"] = quality_score
        tool_context.actions.escalate = True

    return PlanReviewOutput(quality_score=quality_score, notes=notes.strip()).model_dump()


# --- Pre-wrapped ADK FunctionTools with Explicit HITL Gates ---

create_budget_alert_rule_tool = FunctionTool(
    create_budget_alert_rule,
    require_confirmation=requires_alert_approval,
)
submit_quota_increase_request_tool = FunctionTool(
    submit_quota_increase_request,
    require_confirmation=requires_quota_approval,
)
apply_budget_cap_adjustment_tool = FunctionTool(
    apply_budget_cap_adjustment,
    require_confirmation=True,
)
schedule_idle_resource_shutdown_tool = FunctionTool(
    schedule_idle_resource_shutdown,
    require_confirmation=requires_shutdown_approval,
)
record_escalation_ticket_tool = FunctionTool(record_escalation_ticket)
approve_remediation_plan_tool = FunctionTool(approve_remediation_plan)
