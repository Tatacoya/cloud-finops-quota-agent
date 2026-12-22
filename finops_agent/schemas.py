"""Explicit Pydantic v2 JSON input/output schemas and guided error contracts."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

EnvironmentTier = Literal["prod", "staging", "dev"]
SeverityLevel = Literal["low", "medium", "high", "critical"]
BudgetHealth = Literal["healthy", "warning", "critical", "over_budget"]
QuotaHealth = Literal["healthy", "warning", "critical"]


class StrictModel(BaseModel):
    """Base schema rejecting unexpected fields for deterministic tool contracts."""

    model_config = ConfigDict(extra="forbid")


class ToolErrorResponse(StrictModel):
    """Structured, actionable error returned to the LLM for guided self-recovery."""

    status: Literal["error", "blocked_by_policy"] = "error"
    error_code: str = Field(description="Stable machine-readable error identifier.")
    message: str = Field(description="Concise human-readable explanation of what failed.")
    retryable: bool = Field(description="Whether retrying with corrected arguments can succeed.")
    suggested_action: str = Field(description="Concrete next step the agent should take.")
    suggested_tool: str | None = Field(
        default=None, description="Recommended follow-up tool to resolve the error."
    )
    valid_options: list[str] = Field(
        default_factory=list, description="Allowed identifiers/values when applicable."
    )
    example_args: dict[str, Any] = Field(
        default_factory=dict, description="Example valid argument dictionary for retry."
    )


# --- Tool Input Schemas ---


class ListProjectsInput(StrictModel):
    environment: EnvironmentTier | None = Field(
        default=None, description="Optional tier filter: 'prod', 'staging', or 'dev'."
    )


class ProjectBudgetInput(StrictModel):
    project_id: str = Field(
        min_length=3,
        max_length=63,
        pattern=r"^[a-z][a-z0-9-]{2,62}$",
        description="Synthetic GCP project ID (e.g., 'demo-checkout-prod').",
    )


class DetectAnomaliesInput(StrictModel):
    project_id: str = Field(
        min_length=3,
        max_length=63,
        pattern=r"^[a-z][a-z0-9-]{2,62}$",
        description="Synthetic GCP project ID to inspect for spend spikes.",
    )
    min_deviation_pct: float = Field(
        default=20.0,
        ge=0.0,
        le=1000.0,
        description="Minimum percentage increase over the 30-day daily baseline to report.",
    )
    max_results: int = Field(
        default=10,
        ge=1,
        le=50,
        description="Maximum anomalies returned to keep LLM context compact.",
    )


class QuotaCheckInput(StrictModel):
    project_id: str = Field(
        min_length=3,
        max_length=63,
        pattern=r"^[a-z][a-z0-9-]{2,62}$",
        description="Synthetic GCP project ID.",
    )
    region: str | None = Field(
        default=None,
        description="Optional region filter (e.g., 'us-central1', 'us-east1', 'global').",
    )
    min_utilization_pct: float = Field(
        default=0.0,
        ge=0.0,
        le=100.0,
        description="Only return quotas at or above this utilization percentage.",
    )


class IdleResourcesInput(StrictModel):
    project_id: str = Field(
        min_length=3,
        max_length=63,
        pattern=r"^[a-z][a-z0-9-]{2,62}$",
        description="Synthetic GCP project ID.",
    )
    min_monthly_savings_usd: float = Field(
        default=0.0,
        ge=0.0,
        description="Minimum estimated monthly savings (USD) required to include a resource.",
    )


class CreateBudgetAlertInput(StrictModel):
    project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{2,62}$")
    threshold_percent: int = Field(
        ge=10, le=200, description="Budget alert trigger percent (10-200)."
    )
    basis: Literal["actual", "forecasted"] = Field(
        default="actual", description="Trigger on actual MTD spend or forecasted month-end spend."
    )
    channel: Literal["finops-slack", "pager-oncall", "email-digest"] = Field(
        default="finops-slack",
        description="Pre-registered notification channel alias (no raw PII).",
    )


class SubmitQuotaIncreaseInput(StrictModel):
    project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{2,62}$")
    region: str = Field(min_length=2, max_length=32)
    metric: str = Field(min_length=2, max_length=64, description="Quota metric, e.g. 'CPUS'.")
    requested_limit: int = Field(gt=0, le=1_000_000, description="New desired quota limit.")
    business_justification: str = Field(
        min_length=15,
        max_length=500,
        description="Clear justification explaining demand driver and timeframe.",
    )


class ApplyBudgetCapInput(StrictModel):
    project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{2,62}$")
    new_monthly_budget_usd: float = Field(
        gt=0.0, le=1_000_000.0, description="New monthly budget cap in USD."
    )
    reason: str = Field(
        min_length=15,
        max_length=500,
        description="Business justification and cost-center approval context.",
    )


class ScheduleShutdownInput(StrictModel):
    project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{2,62}$")
    resource_ids: list[str] = Field(
        min_length=1, max_length=10, description="One or more idle resource IDs to stop."
    )
    maintenance_window_utc: str = Field(
        default="03:00-04:00 UTC",
        min_length=5,
        max_length=64,
        description="Scheduled stop window in UTC.",
    )
    reason: str = Field(min_length=10, max_length=400)


class EscalationTicketInput(StrictModel):
    project_id: str = Field(pattern=r"^[a-z][a-z0-9-]{2,62}$")
    severity: SeverityLevel
    title: str = Field(min_length=5, max_length=140)
    summary: str = Field(min_length=15, max_length=1000)
    idempotency_key: str | None = Field(
        default=None,
        max_length=80,
        description="Optional caller key preventing duplicate tickets on retries.",
    )


class SavePreferenceInput(StrictModel):
    key: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9_.-]+$")
    value: str = Field(min_length=1, max_length=300)
    scope: str = Field(default="global", max_length=64)


class SearchMemoryInput(StrictModel):
    query: str = Field(min_length=2, max_length=200)


# --- Tool Output Schemas ---


class ProjectSummary(StrictModel):
    project_id: str
    display_name: str
    environment: EnvironmentTier
    cost_center: str
    owner_team: str
    monthly_budget_usd: float
    mtd_spend_usd: float
    utilization_pct: float
    health: BudgetHealth


class ListProjectsOutput(StrictModel):
    status: Literal["success"] = "success"
    total_count: int
    projects: list[ProjectSummary]


class BudgetStatusOutput(StrictModel):
    status: Literal["success"] = "success"
    project_id: str
    environment: EnvironmentTier
    cost_center: str
    owner_team: str
    billing_day_of_month: int
    days_in_month: int
    monthly_budget_usd: float
    mtd_spend_usd: float
    remaining_budget_usd: float
    utilization_pct: float
    daily_burn_rate_usd: float
    forecasted_month_end_usd: float
    forecasted_utilization_pct: float
    health: BudgetHealth
    active_alert_thresholds_pct: list[int]
    breached_thresholds_pct: list[int]
    top_services_usd: dict[str, float]


class CostAnomalyItem(StrictModel):
    anomaly_id: str
    service: str
    sku_category: str
    baseline_daily_usd: float
    observed_daily_usd: float
    deviation_pct: float
    estimated_monthly_impact_usd: float
    severity: SeverityLevel
    suspected_root_cause: str
    recommended_action: str


class DetectAnomaliesOutput(StrictModel):
    status: Literal["success"] = "success"
    project_id: str
    total_matching: int
    truncated: bool
    total_estimated_monthly_impact_usd: float
    anomalies: list[CostAnomalyItem]


class QuotaMetricItem(StrictModel):
    region: str
    service: str
    metric: str
    current_usage: int
    current_limit: int
    utilization_pct: float
    headroom: int
    daily_growth_rate: float
    estimated_days_to_exhaustion: int | None
    health: QuotaHealth


class QuotaCheckOutput(StrictModel):
    status: Literal["success"] = "success"
    project_id: str
    environment: EnvironmentTier
    total_matching: int
    truncated: bool
    critical_count: int
    quotas: list[QuotaMetricItem]


class IdleResourceItem(StrictModel):
    resource_id: str
    resource_type: str
    region: str
    avg_cpu_pct_14d: float
    idle_days: int
    estimated_monthly_savings_usd: float
    protected: bool
    protection_reason: str | None = None


class IdleResourcesOutput(StrictModel):
    status: Literal["success"] = "success"
    project_id: str
    total_matching: int
    truncated: bool
    total_actionable_savings_usd: float
    resources: list[IdleResourceItem]


class CreateBudgetAlertOutput(StrictModel):
    status: Literal["success"] = "success"
    rule_id: str
    project_id: str
    threshold_percent: int
    basis: Literal["actual", "forecasted"]
    channel: str
    already_existed: bool


class SubmitQuotaIncreaseOutput(StrictModel):
    status: Literal["success"] = "success"
    request_id: str
    project_id: str
    region: str
    metric: str
    previous_limit: int
    requested_limit: int
    increase_pct: float
    approval_mode: Literal["human_approved", "auto_approved_low_risk"]
    state: Literal["SUBMITTED"] = "SUBMITTED"
    simulated: bool = True


class ApplyBudgetCapOutput(StrictModel):
    status: Literal["success"] = "success"
    change_id: str
    project_id: str
    previous_monthly_budget_usd: float
    new_monthly_budget_usd: float
    delta_usd: float
    delta_pct: float
    approval_mode: Literal["human_approved"] = "human_approved"
    simulated: bool = True


class ScheduleShutdownOutput(StrictModel):
    status: Literal["success"] = "success"
    schedule_id: str
    project_id: str
    scheduled_resource_ids: list[str]
    maintenance_window_utc: str
    estimated_monthly_savings_usd: float
    approval_mode: Literal["human_approved", "auto_approved_dev"]
    simulated: bool = True


class EscalationTicketOutput(StrictModel):
    status: Literal["success"] = "success"
    ticket_id: str
    project_id: str
    severity: SeverityLevel
    title: str
    redacted_summary: str
    pii_redactions_applied: int
    webhook_secret_configured: bool
    deduplicated: bool
    simulated: bool = True


class SavePreferenceOutput(StrictModel):
    status: Literal["success"] = "success"
    key: str
    scope: str
    stored_value: str
    pii_redactions_applied: int


class SearchMemoryOutput(StrictModel):
    status: Literal["success"] = "success"
    query: str
    match_count: int
    memories: list[dict[str, Any]]


class PlanReviewOutput(StrictModel):
    status: Literal["success"] = "success"
    verdict: Literal["APPROVED"] = "APPROVED"
    quality_score: int = Field(ge=1, le=5)
    notes: str


class FinOpsReviewReport(StrictModel):
    """Structured contract for the governance critic's self-evaluation output."""

    verdict: Literal["APPROVED", "NEEDS_REVISION"]
    quality_score: int = Field(ge=1, le=5)
    grounding_verified: bool
    policy_caps_verified: bool
    hitl_flags_verified: bool
    issues: list[str] = Field(default_factory=list)
    executive_summary: str


TOOL_SCHEMA_MODELS: dict[str, tuple[type[BaseModel], type[BaseModel]]] = {
    "list_monitored_projects": (ListProjectsInput, ListProjectsOutput),
    "get_project_budget_status": (ProjectBudgetInput, BudgetStatusOutput),
    "detect_cost_anomalies": (DetectAnomaliesInput, DetectAnomaliesOutput),
    "check_regional_quota_utilization": (QuotaCheckInput, QuotaCheckOutput),
    "list_idle_compute_resources": (IdleResourcesInput, IdleResourcesOutput),
    "create_budget_alert_rule": (CreateBudgetAlertInput, CreateBudgetAlertOutput),
    "submit_quota_increase_request": (SubmitQuotaIncreaseInput, SubmitQuotaIncreaseOutput),
    "apply_budget_cap_adjustment": (ApplyBudgetCapInput, ApplyBudgetCapOutput),
    "schedule_idle_resource_shutdown": (ScheduleShutdownInput, ScheduleShutdownOutput),
    "record_escalation_ticket": (EscalationTicketInput, EscalationTicketOutput),
    "save_finops_preference": (SavePreferenceInput, SavePreferenceOutput),
    "search_finops_memory": (SearchMemoryInput, SearchMemoryOutput),
}


def export_tool_json_schemas() -> dict[str, dict[str, Any]]:
    """Export explicit JSON Schema (Draft 2020-12) for every tool's input, output, and error."""
    error_schema = ToolErrorResponse.model_json_schema()
    return {
        name: {
            "input": in_model.model_json_schema(),
            "output": out_model.model_json_schema(),
            "error": error_schema,
        }
        for name, (in_model, out_model) in TOOL_SCHEMA_MODELS.items()
    }
