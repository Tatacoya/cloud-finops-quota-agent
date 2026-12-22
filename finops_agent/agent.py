"""Multi-agent ADK application definition for FinOps & Quota Guardian.

Topology:
    finops_coordinator (LlmAgent, Flash — root_agent)
      ├── full_audit_pipeline (SequentialAgent)
      │     ├── parallel_telemetry_collectors (ParallelAgent)
      │     │     ├── budget_analyst_agent (LlmAgent, Flash, read-only)
      │     │     └── quota_analyst_agent  (LlmAgent, Flash, read-only)
      │     └── strategy_review_loop (LoopAgent, max_iterations=2)
      │           ├── optimization_strategist_agent (LlmAgent, Pro)
      │           └── governance_critic_agent       (LlmAgent, Pro, self-eval)
      └── remediation_executor_agent (LlmAgent, Pro, HITL-gated mutations)
"""

from __future__ import annotations

from google.adk.agents import LlmAgent, LoopAgent, ParallelAgent, SequentialAgent
from google.adk.agents.context_cache_config import ContextCacheConfig
from google.adk.apps.app import App, EventsCompactionConfig, ResumabilityConfig
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.plugins import ReflectAndRetryToolPlugin
from google.adk.tools import preload_memory
from google.genai import types

from finops_agent.config import Settings, get_settings
from finops_agent.guardrails import (
    input_security_guardrail,
    output_safety_guardrail,
    tool_policy_guardrail,
)
from finops_agent.memory import schedule_async_memory_sync
from finops_agent.observability import FinOpsObservabilityPlugin
from finops_agent.prompts import (
    AGENT_CONSTITUTION,
    BUDGET_ANALYST_INSTRUCTION,
    COORDINATOR_INSTRUCTION,
    GOVERNANCE_CRITIC_INSTRUCTION,
    QUOTA_ANALYST_INSTRUCTION,
    REMEDIATION_EXECUTOR_INSTRUCTION,
    STRATEGIST_INSTRUCTION,
)
from finops_agent.routing import build_gemini_model
from finops_agent.tools import (
    apply_budget_cap_adjustment_tool,
    approve_remediation_plan_tool,
    check_regional_quota_utilization,
    create_budget_alert_rule_tool,
    detect_cost_anomalies,
    get_project_budget_status,
    list_idle_compute_resources,
    list_monitored_projects,
    record_escalation_ticket_tool,
    save_finops_preference,
    schedule_idle_resource_shutdown_tool,
    search_finops_memory,
    submit_quota_increase_request_tool,
)


def _deterministic_gen_config(temperature: float = 0.1) -> types.GenerateContentConfig:
    """Low-temperature config keeping financial/quota reasoning factual and stable."""
    return types.GenerateContentConfig(temperature=temperature)


def build_root_agent(settings: Settings | None = None) -> LlmAgent:
    """Construct a fresh multi-agent hierarchy (each agent has a unique parent)."""
    cfg = settings or get_settings()
    fast_llm = build_gemini_model(cfg.fast_model)
    pro_llm = build_gemini_model(cfg.reasoning_model)

    # --- 1. Parallel read-only telemetry collectors (Flash tier) ---
    budget_analyst = LlmAgent(
        name="budget_analyst_agent",
        model=fast_llm,
        description=(
            "Read-only specialist that gathers project budgets, burn rates, forecasts, "
            "cost anomalies, and idle compute resources."
        ),
        static_instruction=AGENT_CONSTITUTION,
        instruction=BUDGET_ANALYST_INSTRUCTION,
        generate_content_config=_deterministic_gen_config(0.0),
        tools=[
            list_monitored_projects,
            get_project_budget_status,
            detect_cost_anomalies,
            list_idle_compute_resources,
        ],
        output_key="budget_findings",
        before_model_callback=input_security_guardrail,
        after_model_callback=output_safety_guardrail,
    )

    quota_analyst = LlmAgent(
        name="quota_analyst_agent",
        model=fast_llm,
        description=(
            "Read-only specialist that inspects regional quota utilization, headroom, "
            "and estimated days to exhaustion."
        ),
        static_instruction=AGENT_CONSTITUTION,
        instruction=QUOTA_ANALYST_INSTRUCTION,
        generate_content_config=_deterministic_gen_config(0.0),
        tools=[
            list_monitored_projects,
            check_regional_quota_utilization,
        ],
        output_key="quota_findings",
        before_model_callback=input_security_guardrail,
        after_model_callback=output_safety_guardrail,
    )

    parallel_collectors = ParallelAgent(
        name="parallel_telemetry_collectors",
        description="Runs budget and quota telemetry collection concurrently.",
        sub_agents=[budget_analyst, quota_analyst],
    )

    # --- 2. Strategy synthesis + self-evaluation critic loop (Pro tier) ---
    strategist = LlmAgent(
        name="optimization_strategist_agent",
        model=pro_llm,
        description=(
            "Pro-tier FinOps strategist that synthesizes root causes, cost/risk "
            "trade-offs, and prioritized remediation plans."
        ),
        static_instruction=AGENT_CONSTITUTION,
        instruction=STRATEGIST_INSTRUCTION,
        generate_content_config=_deterministic_gen_config(0.2),
        output_key="remediation_plan",
        before_model_callback=input_security_guardrail,
        after_model_callback=output_safety_guardrail,
    )

    governance_critic = LlmAgent(
        name="governance_critic_agent",
        model=pro_llm,
        description=(
            "Pro-tier self-evaluation critic that audits remediation plans for "
            "numerical grounding, policy caps, protected resources, and HITL flags."
        ),
        static_instruction=AGENT_CONSTITUTION,
        instruction=GOVERNANCE_CRITIC_INSTRUCTION,
        generate_content_config=_deterministic_gen_config(0.0),
        tools=[approve_remediation_plan_tool],
        output_key="review_feedback",
        before_model_callback=input_security_guardrail,
        after_model_callback=output_safety_guardrail,
    )

    strategy_review_loop = LoopAgent(
        name="strategy_review_loop",
        description="Iteratively drafts and self-evaluates the remediation plan (max 2 passes).",
        sub_agents=[strategist, governance_critic],
        max_iterations=2,
    )

    full_audit_pipeline = SequentialAgent(
        name="full_audit_pipeline",
        description=(
            "End-to-end FinOps & quota audit pipeline: collects budget and quota "
            "telemetry in parallel, then synthesizes and self-audits a remediation plan."
        ),
        sub_agents=[parallel_collectors, strategy_review_loop],
    )

    # --- 3. Dedicated HITL-gated remediation executor (Pro tier, separation of duties) ---
    remediation_executor = LlmAgent(
        name="remediation_executor_agent",
        model=pro_llm,
        description=(
            "Pro-tier executor for state-changing FinOps actions: budget alert rules, "
            "quota increase requests, budget cap adjustments, idle resource shutdowns, "
            "and escalation tickets. Enforces policy guardrails and HITL approvals."
        ),
        static_instruction=AGENT_CONSTITUTION,
        instruction=REMEDIATION_EXECUTOR_INSTRUCTION,
        generate_content_config=_deterministic_gen_config(0.0),
        tools=[
            # Read-only verification tools
            list_monitored_projects,
            get_project_budget_status,
            detect_cost_anomalies,
            check_regional_quota_utilization,
            list_idle_compute_resources,
            # HITL-gated & policy-checked mutating tools
            create_budget_alert_rule_tool,
            submit_quota_increase_request_tool,
            apply_budget_cap_adjustment_tool,
            schedule_idle_resource_shutdown_tool,
            record_escalation_ticket_tool,
        ],
        before_model_callback=input_security_guardrail,
        after_model_callback=output_safety_guardrail,
        before_tool_callback=tool_policy_guardrail,
    )

    # --- 4. Root coordinator (Flash tier) ---
    return LlmAgent(
        name="finops_coordinator",
        model=fast_llm,
        description=(
            "Enterprise FinOps & Quota Guardian coordinator. Handles quick read-only "
            "lookups and user preferences, delegates full audits to full_audit_pipeline, "
            "and routes mutations to remediation_executor_agent."
        ),
        static_instruction=AGENT_CONSTITUTION,
        instruction=COORDINATOR_INSTRUCTION,
        generate_content_config=_deterministic_gen_config(0.1),
        tools=[
            list_monitored_projects,
            get_project_budget_status,
            detect_cost_anomalies,
            check_regional_quota_utilization,
            list_idle_compute_resources,
            save_finops_preference,
            search_finops_memory,
            preload_memory,
        ],
        sub_agents=[full_audit_pipeline, remediation_executor],
        before_model_callback=input_security_guardrail,
        after_model_callback=output_safety_guardrail,
        before_tool_callback=tool_policy_guardrail,
        after_agent_callback=schedule_async_memory_sync,
    )


def build_app(
    settings: Settings | None = None,
    *,
    observability_plugin: FinOpsObservabilityPlugin | None = None,
) -> App:
    """Build the resumable ADK ``App`` with compaction, caching, retry, and telemetry."""
    cfg = settings or get_settings()
    obs_plugin = observability_plugin or FinOpsObservabilityPlugin()
    retry_plugin = ReflectAndRetryToolPlugin(
        max_retries=2,
        throw_exception_if_retry_exceeded=False,
    )

    return App(
        name=cfg.app_name,
        root_agent=build_root_agent(cfg),
        plugins=[obs_plugin, retry_plugin],
        events_compaction_config=EventsCompactionConfig(
            summarizer=LlmEventSummarizer(llm=build_gemini_model(cfg.fast_model)),
            compaction_interval=cfg.compaction_interval,
            overlap_size=cfg.compaction_overlap,
            token_threshold=12_000,
            event_retention_size=4,
        ),
        context_cache_config=ContextCacheConfig(
            min_tokens=cfg.cache_min_tokens,
            ttl_seconds=cfg.cache_ttl_seconds,
            cache_intervals=cfg.cache_intervals,
        ),
        resumability_config=ResumabilityConfig(is_resumable=True),
    )


# Module-level exports expected by `adk web`, `adk run`, `agents-cli`, and `AgentEvaluator`.
observability_plugin = FinOpsObservabilityPlugin()
app = build_app(observability_plugin=observability_plugin)
root_agent = app.root_agent
