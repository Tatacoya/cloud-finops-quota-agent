"""Tests for tool schemas, docstrings, ADK declarations, and guided recovery errors."""

from __future__ import annotations

import pytest
from google.adk.tools import FunctionTool

from finops_agent.schemas import (
    TOOL_SCHEMA_MODELS,
    ApplyBudgetCapOutput,
    BudgetStatusOutput,
    CreateBudgetAlertOutput,
    DetectAnomaliesOutput,
    EscalationTicketOutput,
    IdleResourcesOutput,
    ListProjectsOutput,
    QuotaCheckOutput,
    ScheduleShutdownOutput,
    SubmitQuotaIncreaseOutput,
    ToolErrorResponse,
    export_tool_json_schemas,
)
from finops_agent.tools import (
    apply_budget_cap_adjustment,
    apply_budget_cap_adjustment_tool,
    approve_remediation_plan,
    approve_remediation_plan_tool,
    check_regional_quota_utilization,
    create_budget_alert_rule,
    create_budget_alert_rule_tool,
    detect_cost_anomalies,
    get_project_budget_status,
    list_idle_compute_resources,
    list_monitored_projects,
    record_escalation_ticket,
    record_escalation_ticket_tool,
    save_finops_preference,
    schedule_idle_resource_shutdown,
    schedule_idle_resource_shutdown_tool,
    search_finops_memory,
    submit_quota_increase_request,
    submit_quota_increase_request_tool,
)

ALL_TOOL_FUNCS = [
    list_monitored_projects,
    get_project_budget_status,
    detect_cost_anomalies,
    check_regional_quota_utilization,
    list_idle_compute_resources,
    create_budget_alert_rule,
    submit_quota_increase_request,
    apply_budget_cap_adjustment,
    schedule_idle_resource_shutdown,
    record_escalation_ticket,
    save_finops_preference,
    search_finops_memory,
    approve_remediation_plan,
]


@pytest.mark.parametrize("func", ALL_TOOL_FUNCS, ids=lambda f: f.__name__)
def test_every_tool_has_comprehensive_docstring(func):
    doc = func.__doc__ or ""
    assert len(doc) >= 200, f"{func.__name__} docstring is too short"
    assert "Args:" in doc
    assert "Returns:" in doc
    assert "Side effects:" in doc


def test_adk_function_declarations_expose_params_without_tool_context():
    tools = [
        FunctionTool(list_monitored_projects),
        FunctionTool(get_project_budget_status),
        FunctionTool(detect_cost_anomalies),
        FunctionTool(check_regional_quota_utilization),
        FunctionTool(list_idle_compute_resources),
        create_budget_alert_rule_tool,
        submit_quota_increase_request_tool,
        apply_budget_cap_adjustment_tool,
        schedule_idle_resource_shutdown_tool,
        record_escalation_ticket_tool,
        approve_remediation_plan_tool,
        FunctionTool(save_finops_preference),
        FunctionTool(search_finops_memory),
    ]
    for tool in tools:
        decl = tool._get_declaration()
        assert decl is not None
        assert decl.description
        json_schema = getattr(decl, "parameters_json_schema", None) or {}
        if json_schema:
            props = set((json_schema.get("properties") or {}).keys())
        elif decl.parameters and decl.parameters.properties:
            props = set(decl.parameters.properties.keys())
        else:
            props = set()
        assert "tool_context" not in props, f"{tool.name} leaked tool_context into declaration"
        if tool.name != "list_monitored_projects":
            assert len(props) >= 1, f"{tool.name} declaration has no parameters"


def test_export_tool_json_schemas_complete():
    import json
    from pathlib import Path

    exported = export_tool_json_schemas()
    assert set(exported.keys()) == set(TOOL_SCHEMA_MODELS.keys())
    for name, bundle in exported.items():
        assert set(bundle.keys()) == {"input", "output", "error"}, name
        assert bundle["input"].get("additionalProperties") is False
        assert bundle["output"].get("additionalProperties") is False
        assert "error_code" in bundle["error"]["properties"]

    schema_file = Path(__file__).resolve().parent.parent / "schemas" / "tools_schema.json"
    assert schema_file.is_file()
    assert json.loads(schema_file.read_text(encoding="utf-8")) == exported


def test_list_projects_and_filter():
    all_res = ListProjectsOutput.model_validate(list_monitored_projects())
    assert all_res.total_count == 4

    prod_res = ListProjectsOutput.model_validate(list_monitored_projects(environment="prod"))
    assert prod_res.total_count == 2
    assert {p.project_id for p in prod_res.projects} == {
        "demo-analytics-prod",
        "demo-checkout-prod",
    }

    err = ToolErrorResponse.model_validate(list_monitored_projects(environment="qa"))
    assert err.error_code == "INVALID_ENVIRONMENT"
    assert err.retryable is True
    assert err.valid_options == ["prod", "staging", "dev"]


def test_budget_status_math_and_guided_error():
    res = BudgetStatusOutput.model_validate(get_project_budget_status("demo-checkout-prod"))
    assert res.utilization_pct == 92.0
    assert res.remaining_budget_usd == 3200.0
    assert res.daily_burn_rate_usd == 1840.0
    assert res.forecasted_month_end_usd == 55200.0
    assert res.forecasted_utilization_pct == 138.0
    assert res.health == "critical"
    assert res.breached_thresholds_pct == [50, 80, 90]

    over = BudgetStatusOutput.model_validate(get_project_budget_status("demo-analytics-prod"))
    assert over.health == "over_budget"
    assert over.remaining_budget_usd == -1400.0

    err = ToolErrorResponse.model_validate(get_project_budget_status("demo-unknown"))
    assert err.error_code == "PROJECT_NOT_FOUND"
    assert err.suggested_tool == "list_monitored_projects"
    assert "demo-checkout-prod" in err.valid_options

    bad = ToolErrorResponse.model_validate(get_project_budget_status("!!"))
    assert bad.error_code == "INVALID_INPUT_SCHEMA"


def test_detect_anomalies_truncation_for_context_compaction():
    full = DetectAnomaliesOutput.model_validate(detect_cost_anomalies("demo-checkout-prod"))
    assert full.total_matching == 2
    assert full.truncated is False
    # Sorted by highest monthly impact first.
    assert full.anomalies[0].anomaly_id == "ANOM-CHK-01"

    capped = DetectAnomaliesOutput.model_validate(
        detect_cost_anomalies("demo-checkout-prod", max_results=1)
    )
    assert capped.total_matching == 2
    assert capped.truncated is True
    assert len(capped.anomalies) == 1


def test_quota_check_and_invalid_region():
    res = QuotaCheckOutput.model_validate(
        check_regional_quota_utilization("demo-checkout-prod", region="us-central1")
    )
    assert res.critical_count == 1
    assert res.quotas[0].metric == "CPUS"
    assert res.quotas[0].headroom == 45
    assert res.quotas[0].estimated_days_to_exhaustion == 5

    err = ToolErrorResponse.model_validate(
        check_regional_quota_utilization("demo-checkout-prod", region="mars-west1")
    )
    assert err.error_code == "INVALID_REGION"
    assert "us-central1" in err.valid_options


def test_idle_resources_excludes_protected_from_actionable_savings():
    res = IdleResourcesOutput.model_validate(list_idle_compute_resources("demo-checkout-prod"))
    assert res.total_matching == 2
    assert res.total_actionable_savings_usd == 640.0


def test_create_budget_alert_idempotent():
    first = CreateBudgetAlertOutput.model_validate(
        create_budget_alert_rule("demo-checkout-prod", 85, basis="forecasted")
    )
    second = CreateBudgetAlertOutput.model_validate(
        create_budget_alert_rule("demo-checkout-prod", 85, basis="forecasted")
    )
    assert first.already_existed is False
    assert second.already_existed is True
    assert first.rule_id == second.rule_id


def test_quota_increase_validation_and_success():
    below = ToolErrorResponse.model_validate(
        submit_quota_increase_request(
            "demo-storefront-dev",
            "us-central1",
            "CPUS",
            80,
            "Testing below current limit behavior.",
        )
    )
    assert below.error_code == "QUOTA_INCREASE_BELOW_CURRENT"

    missing_metric = ToolErrorResponse.model_validate(
        submit_quota_increase_request(
            "demo-storefront-dev",
            "us-central1",
            "TPU_V5E",
            10,
            "Testing missing metric guided error.",
        )
    )
    assert missing_metric.error_code == "QUOTA_METRIC_NOT_FOUND"

    ok = SubmitQuotaIncreaseOutput.model_validate(
        submit_quota_increase_request(
            "demo-storefront-dev",
            "us-central1",
            "CPUS",
            120,
            "Add 20% headroom for sprint integration tests.",
        )
    )
    assert ok.approval_mode == "auto_approved_low_risk"
    assert ok.increase_pct == 20.0
    assert ok.simulated is True


def test_budget_adjustment_and_shutdown_and_ticket_dedup():
    bdg = ApplyBudgetCapOutput.model_validate(
        apply_budget_cap_adjustment(
            "demo-analytics-prod",
            32000.0,
            "Temporary buffer while partition filter rollout completes.",
        )
    )
    assert bdg.delta_usd == 7000.0
    assert bdg.delta_pct == 28.0

    noop = ToolErrorResponse.model_validate(
        apply_budget_cap_adjustment(
            "demo-analytics-prod",
            32000.0,
            "Duplicate request with identical target budget.",
        )
    )
    assert noop.error_code == "NO_OP_BUDGET_CHANGE"

    stop = ScheduleShutdownOutput.model_validate(
        schedule_idle_resource_shutdown(
            "demo-storefront-dev",
            ["vm-dev-sandbox-07"],
            "Idle 15 days at 0.3% CPU.",
        )
    )
    assert stop.approval_mode == "auto_approved_dev"
    assert stop.estimated_monthly_savings_usd == 180.0

    t1 = EscalationTicketOutput.model_validate(
        record_escalation_ticket(
            "demo-analytics-prod",
            "critical",
            "BigQuery spike",
            "Contact bob.smith@example.com or 555-019-2233 about unpartitioned scan.",
            idempotency_key="dup-key-1",
        )
    )
    t2 = EscalationTicketOutput.model_validate(
        record_escalation_ticket(
            "demo-analytics-prod",
            "critical",
            "BigQuery spike",
            "Contact bob.smith@example.com or 555-019-2233 about unpartitioned scan.",
            idempotency_key="dup-key-1",
        )
    )
    assert t1.ticket_id == t2.ticket_id
    assert t1.deduplicated is False and t2.deduplicated is True
    assert "bob.smith@example.com" not in t1.redacted_summary
    assert t1.pii_redactions_applied == 2
