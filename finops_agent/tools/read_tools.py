"""Read-only FinOps and quota inspection tools with strict schemas and guided errors."""

from __future__ import annotations

import math
from typing import Any

from pydantic import ValidationError

from finops_agent.config import get_settings
from finops_agent.data import (
    BILLING_DAY_OF_MONTH,
    DAYS_IN_MONTH,
    STORE,
    VALID_REGIONS,
    compact_items,
)
from finops_agent.observability.tracing import traced_span
from finops_agent.schemas import (
    BudgetHealth,
    BudgetStatusOutput,
    CostAnomalyItem,
    DetectAnomaliesInput,
    DetectAnomaliesOutput,
    IdleResourceItem,
    IdleResourcesInput,
    IdleResourcesOutput,
    ListProjectsInput,
    ListProjectsOutput,
    ProjectBudgetInput,
    ProjectSummary,
    QuotaCheckInput,
    QuotaCheckOutput,
    QuotaHealth,
    QuotaMetricItem,
    ToolErrorResponse,
)


def _budget_health(utilization_pct: float, forecasted_pct: float) -> BudgetHealth:
    if utilization_pct > 100.0:
        return "over_budget"
    if utilization_pct >= 90.0 or forecasted_pct >= 120.0:
        return "critical"
    if utilization_pct >= 75.0 or forecasted_pct >= 100.0:
        return "warning"
    return "healthy"


def _quota_health(utilization_pct: float) -> QuotaHealth:
    if utilization_pct >= 90.0:
        return "critical"
    if utilization_pct >= 75.0:
        return "warning"
    return "healthy"


def _project_not_found_error(project_id: str) -> dict[str, Any]:
    valid = STORE.project_ids()
    return ToolErrorResponse(
        error_code="PROJECT_NOT_FOUND",
        message=f"Project '{project_id}' is not in the monitored FinOps portfolio.",
        retryable=True,
        suggested_action=(
            "Call list_monitored_projects() or retry using one of the valid project IDs "
            "listed in valid_options. Do not fabricate metrics for unknown projects."
        ),
        suggested_tool="list_monitored_projects",
        valid_options=valid,
        example_args={"project_id": valid[0]},
    ).model_dump()


def _validation_error(exc: ValidationError, example_args: dict[str, Any]) -> dict[str, Any]:
    first = exc.errors()[0]
    field = ".".join(str(part) for part in first.get("loc", ())) or "input"
    return ToolErrorResponse(
        error_code="INVALID_INPUT_SCHEMA",
        message=f"Validation failed for '{field}': {first.get('msg', 'invalid value')}.",
        retryable=True,
        suggested_action="Correct the argument to match the documented schema and retry once.",
        example_args=example_args,
    ).model_dump()


def list_monitored_projects(environment: str | None = None) -> dict[str, Any]:
    """List all synthetic cloud projects monitored by FinOps & Quota Guardian.

    Use this read-only discovery tool first when the user asks for a portfolio-wide
    overview, does not specify an exact ``project_id``, or after receiving a
    ``PROJECT_NOT_FOUND`` error from another tool. Do not use it to inspect
    per-SKU anomalies or regional quotas (call the dedicated tools instead).

    Side effects: None (read-only, idempotent, no human approval required).

    Args:
        environment: Optional environment tier filter. Must be one of ``"prod"``,
            ``"staging"``, or ``"dev"``. Omit or pass ``None`` to list all projects.

    Returns:
        JSON dict matching ``ListProjectsOutput``:
        ``{"status": "success", "total_count": int, "projects": [...]}`` where each
        project contains ``project_id``, ``display_name``, ``environment``,
        ``cost_center``, ``owner_team``, ``monthly_budget_usd``, ``mtd_spend_usd``,
        ``utilization_pct``, and ``health``.

        On failure, returns ``ToolErrorResponse`` with ``error_code="INVALID_ENVIRONMENT"``
        and ``valid_options=["prod", "staging", "dev"]``.
    """
    with traced_span(
        "finops.data.list_monitored_projects", {"finops.environment_filter": environment}
    ):
        if environment is not None and environment not in {"prod", "staging", "dev"}:
            return ToolErrorResponse(
                error_code="INVALID_ENVIRONMENT",
                message=f"Unsupported environment filter '{environment}'.",
                retryable=True,
                suggested_action="Retry with 'prod', 'staging', 'dev', or omit environment.",
                suggested_tool="list_monitored_projects",
                valid_options=["prod", "staging", "dev"],
                example_args={"environment": "prod"},
            ).model_dump()

        try:
            parsed = ListProjectsInput(environment=environment)  # type: ignore[arg-type]
        except ValidationError as exc:
            return _validation_error(exc, {"environment": "prod"})

        summaries: list[ProjectSummary] = []
        for pid in STORE.project_ids():
            proj = STORE.projects[pid]
            if parsed.environment and proj["environment"] != parsed.environment:
                continue
            budget = float(proj["monthly_budget_usd"])
            spend = float(proj["mtd_spend_usd"])
            util = round((spend / budget) * 100.0, 2)
            forecast = (spend / BILLING_DAY_OF_MONTH) * DAYS_IN_MONTH
            forecast_pct = (forecast / budget) * 100.0
            summaries.append(
                ProjectSummary(
                    project_id=pid,
                    display_name=proj["display_name"],
                    environment=proj["environment"],
                    cost_center=proj["cost_center"],
                    owner_team=proj["owner_team"],
                    monthly_budget_usd=budget,
                    mtd_spend_usd=spend,
                    utilization_pct=util,
                    health=_budget_health(util, forecast_pct),
                )
            )

        return ListProjectsOutput(total_count=len(summaries), projects=summaries).model_dump()


def get_project_budget_status(project_id: str) -> dict[str, Any]:
    """Retrieve month-to-date spend, burn rate, forecast, and alert breaches for a project.

    Use this tool whenever a user asks about a project's budget, remaining balance,
    daily burn rate, forecasted month-end spend, or which alert thresholds have
    already been crossed. Pair with ``detect_cost_anomalies`` when ``health`` is
    ``"warning"``, ``"critical"``, or ``"over_budget"``.

    Side effects: None (read-only, idempotent, no human approval required).

    Args:
        project_id: Exact lowercase project identifier (e.g., ``"demo-checkout-prod"``).

    Returns:
        JSON dict matching ``BudgetStatusOutput`` including ``monthly_budget_usd``,
        ``mtd_spend_usd``, ``remaining_budget_usd``, ``utilization_pct``,
        ``daily_burn_rate_usd``, ``forecasted_month_end_usd``,
        ``forecasted_utilization_pct``, ``health``, ``active_alert_thresholds_pct``,
        ``breached_thresholds_pct``, and ``top_services_usd``.

        On failure, returns ``ToolErrorResponse`` (``INVALID_INPUT_SCHEMA`` or
        ``PROJECT_NOT_FOUND`` with ``valid_options``).
    """
    with traced_span("finops.data.get_project_budget_status", {"finops.project_id": project_id}):
        try:
            parsed = ProjectBudgetInput(project_id=project_id.strip().lower())
        except ValidationError as exc:
            return _validation_error(exc, {"project_id": "demo-checkout-prod"})

        proj = STORE.get_project(parsed.project_id)
        if proj is None:
            return _project_not_found_error(parsed.project_id)

        budget = float(proj["monthly_budget_usd"])
        spend = float(proj["mtd_spend_usd"])
        remaining = round(budget - spend, 2)
        util_pct = round((spend / budget) * 100.0, 2)
        burn_rate = round(spend / BILLING_DAY_OF_MONTH, 2)
        forecast = round((spend / BILLING_DAY_OF_MONTH) * DAYS_IN_MONTH, 2)
        forecast_pct = round((forecast / budget) * 100.0, 2)
        thresholds = sorted(set(int(t) for t in proj["alert_thresholds_pct"]))
        breached = [t for t in thresholds if util_pct >= t]

        return BudgetStatusOutput(
            project_id=parsed.project_id,
            environment=proj["environment"],
            cost_center=proj["cost_center"],
            owner_team=proj["owner_team"],
            billing_day_of_month=BILLING_DAY_OF_MONTH,
            days_in_month=DAYS_IN_MONTH,
            monthly_budget_usd=budget,
            mtd_spend_usd=spend,
            remaining_budget_usd=remaining,
            utilization_pct=util_pct,
            daily_burn_rate_usd=burn_rate,
            forecasted_month_end_usd=forecast,
            forecasted_utilization_pct=forecast_pct,
            health=_budget_health(util_pct, forecast_pct),
            active_alert_thresholds_pct=thresholds,
            breached_thresholds_pct=breached,
            top_services_usd=dict(proj["top_services_usd"]),
        ).model_dump()


def detect_cost_anomalies(
    project_id: str,
    min_deviation_pct: float = 20.0,
    max_results: int = 10,
) -> dict[str, Any]:
    """Detect service/SKU daily spend spikes above the 30-day baseline for a project.

    Use this tool to investigate *why* a project is trending over budget or to
    gather suspected root causes and recommended remediations before proposing a
    budget increase. Results are sorted by highest estimated monthly impact and
    capped by ``max_results`` to prevent context-window bloat.

    Side effects: None (read-only, idempotent, no human approval required).

    Args:
        project_id: Exact lowercase project identifier (e.g., ``"demo-analytics-prod"``).
        min_deviation_pct: Minimum percentage jump above the 30-day daily baseline
            (0 to 1000, default ``20.0``).
        max_results: Maximum anomaly records to return (1 to 50, default ``10``).

    Returns:
        JSON dict matching ``DetectAnomaliesOutput`` with ``total_matching``,
        ``truncated``, ``total_estimated_monthly_impact_usd``, and ``anomalies``.
        Returns ``ToolErrorResponse`` on invalid input or unknown ``project_id``.
    """
    with traced_span(
        "finops.data.detect_cost_anomalies",
        {"finops.project_id": project_id, "finops.min_deviation_pct": min_deviation_pct},
    ):
        try:
            parsed = DetectAnomaliesInput(
                project_id=project_id.strip().lower(),
                min_deviation_pct=min_deviation_pct,
                max_results=max_results,
            )
        except ValidationError as exc:
            return _validation_error(
                exc,
                {"project_id": "demo-analytics-prod", "min_deviation_pct": 20.0, "max_results": 10},
            )

        proj = STORE.get_project(parsed.project_id)
        if proj is None:
            return _project_not_found_error(parsed.project_id)

        items: list[CostAnomalyItem] = []
        for raw in proj["anomalies"]:
            baseline = float(raw["baseline_daily_usd"])
            observed = float(raw["observed_daily_usd"])
            deviation = (
                round(((observed - baseline) / baseline) * 100.0, 2) if baseline > 0 else 0.0
            )
            if deviation < parsed.min_deviation_pct:
                continue
            monthly_impact = round(max(0.0, observed - baseline) * DAYS_IN_MONTH, 2)
            items.append(
                CostAnomalyItem(
                    anomaly_id=raw["anomaly_id"],
                    service=raw["service"],
                    sku_category=raw["sku_category"],
                    baseline_daily_usd=baseline,
                    observed_daily_usd=observed,
                    deviation_pct=deviation,
                    estimated_monthly_impact_usd=monthly_impact,
                    severity=raw["severity"],
                    suspected_root_cause=raw["suspected_root_cause"],
                    recommended_action=raw["recommended_action"],
                )
            )

        items.sort(key=lambda a: a.estimated_monthly_impact_usd, reverse=True)
        cap = min(parsed.max_results, get_settings().max_tool_items_in_context)
        compacted, truncated = compact_items(items, cap)
        total_impact = round(sum(a.estimated_monthly_impact_usd for a in items), 2)

        return DetectAnomaliesOutput(
            project_id=parsed.project_id,
            total_matching=len(items),
            truncated=truncated,
            total_estimated_monthly_impact_usd=total_impact,
            anomalies=compacted,
        ).model_dump()


def check_regional_quota_utilization(
    project_id: str,
    region: str | None = None,
    min_utilization_pct: float = 0.0,
) -> dict[str, Any]:
    """Inspect regional quota usage, remaining headroom, and days to exhaustion.

    Use this tool before recommending or submitting a quota increase request so
    that every request is grounded in the exact current limit, region, and
    projected exhaustion window.

    Side effects: None (read-only, idempotent, no human approval required).

    Args:
        project_id: Exact lowercase project identifier (e.g., ``"demo-ml-staging"``).
        region: Optional region filter (``"us-central1"``, ``"us-east1"``,
            ``"europe-west1"``, or ``"global"``). Omit to inspect all regions.
        min_utilization_pct: Only include quotas at or above this percentage (0-100).

    Returns:
        JSON dict matching ``QuotaCheckOutput`` sorted from highest utilization to
        lowest, with ``critical_count`` (quotas >= 90%) and
        ``estimated_days_to_exhaustion`` (``None`` when daily growth rate is 0).

        Error codes: ``INVALID_INPUT_SCHEMA``, ``PROJECT_NOT_FOUND``, ``INVALID_REGION``.
    """
    with traced_span(
        "finops.data.check_regional_quota_utilization",
        {"finops.project_id": project_id, "finops.region": region},
    ):
        norm_region = region.strip().lower() if isinstance(region, str) and region.strip() else None
        try:
            parsed = QuotaCheckInput(
                project_id=project_id.strip().lower(),
                region=norm_region,
                min_utilization_pct=min_utilization_pct,
            )
        except ValidationError as exc:
            return _validation_error(
                exc,
                {"project_id": "demo-checkout-prod", "region": "us-central1"},
            )

        proj = STORE.get_project(parsed.project_id)
        if proj is None:
            return _project_not_found_error(parsed.project_id)

        if parsed.region is not None and parsed.region not in VALID_REGIONS:
            return ToolErrorResponse(
                error_code="INVALID_REGION",
                message=f"Region '{parsed.region}' is not a recognized monitored region.",
                retryable=True,
                suggested_action="Retry with one of the regions in valid_options, or omit region.",
                suggested_tool="check_regional_quota_utilization",
                valid_options=list(VALID_REGIONS),
                example_args={"project_id": parsed.project_id, "region": "us-central1"},
            ).model_dump()

        items: list[QuotaMetricItem] = []
        for raw in proj["quotas"]:
            if parsed.region and raw["region"] != parsed.region:
                continue
            usage = int(raw["current_usage"])
            limit = int(raw["current_limit"])
            util_pct = round((usage / limit) * 100.0, 2) if limit > 0 else 0.0
            if util_pct < parsed.min_utilization_pct:
                continue
            headroom = max(0, limit - usage)
            growth = float(raw["daily_growth_rate"])
            days_left = math.floor(headroom / growth) if growth > 0 else None
            items.append(
                QuotaMetricItem(
                    region=raw["region"],
                    service=raw["service"],
                    metric=raw["metric"],
                    current_usage=usage,
                    current_limit=limit,
                    utilization_pct=util_pct,
                    headroom=headroom,
                    daily_growth_rate=growth,
                    estimated_days_to_exhaustion=days_left,
                    health=_quota_health(util_pct),
                )
            )

        items.sort(key=lambda q: q.utilization_pct, reverse=True)
        critical_count = sum(1 for q in items if q.health == "critical")
        compacted, truncated = compact_items(items, get_settings().max_tool_items_in_context)

        return QuotaCheckOutput(
            project_id=parsed.project_id,
            environment=proj["environment"],
            total_matching=len(items),
            truncated=truncated,
            critical_count=critical_count,
            quotas=compacted,
        ).model_dump()


def list_idle_compute_resources(
    project_id: str,
    min_monthly_savings_usd: float = 0.0,
) -> dict[str, Any]:
    """List underutilized compute resources and estimated monthly savings for a project.

    Use this tool to identify cost-saving shutdown candidates before asking to
    increase a budget or quota. Always inspect the ``protected`` flag: resources
    with ``protected=True`` (such as disaster-recovery warm standbys) are excluded
    from ``total_actionable_savings_usd`` and MUST NOT be scheduled for shutdown.

    Side effects: None (read-only, idempotent, no human approval required).

    Args:
        project_id: Exact lowercase project identifier (e.g., ``"demo-ml-staging"``).
        min_monthly_savings_usd: Minimum monthly savings threshold in USD (default ``0.0``).

    Returns:
        JSON dict matching ``IdleResourcesOutput`` with ``total_actionable_savings_usd``
        (unprotected resources only) and ``resources`` sorted by highest savings.
        Returns ``ToolErrorResponse`` on invalid input or unknown ``project_id``.
    """
    with traced_span("finops.data.list_idle_compute_resources", {"finops.project_id": project_id}):
        try:
            parsed = IdleResourcesInput(
                project_id=project_id.strip().lower(),
                min_monthly_savings_usd=min_monthly_savings_usd,
            )
        except ValidationError as exc:
            return _validation_error(exc, {"project_id": "demo-ml-staging"})

        proj = STORE.get_project(parsed.project_id)
        if proj is None:
            return _project_not_found_error(parsed.project_id)

        items = [
            IdleResourceItem(**raw)
            for raw in proj["idle_resources"]
            if float(raw["estimated_monthly_savings_usd"]) >= parsed.min_monthly_savings_usd
        ]
        items.sort(key=lambda r: r.estimated_monthly_savings_usd, reverse=True)
        actionable = round(
            sum(r.estimated_monthly_savings_usd for r in items if not r.protected), 2
        )
        compacted, truncated = compact_items(items, get_settings().max_tool_items_in_context)

        return IdleResourcesOutput(
            project_id=parsed.project_id,
            total_matching=len(items),
            truncated=truncated,
            total_actionable_savings_usd=actionable,
            resources=compacted,
        ).model_dump()
