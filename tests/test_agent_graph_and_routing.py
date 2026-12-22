"""Tests for multi-agent topology, separation of duties, model routing, and App config."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from google.adk.agents import LlmAgent, LoopAgent, ParallelAgent, SequentialAgent
from google.genai import types

from finops_agent.agent import build_app
from finops_agent.config import Settings
from finops_agent.prompts import AGENT_CONSTITUTION
from finops_agent.routing import select_model_tier
from finops_agent.runner import (
    CONFIRMATION_TOOL_NAME,
    build_confirmation_response,
    create_runner,
    extract_confirmation_requests,
)

MUTATING_NAMES = {
    "create_budget_alert_rule",
    "submit_quota_increase_request",
    "apply_budget_cap_adjustment",
    "schedule_idle_resource_shutdown",
    "record_escalation_ticket",
}


def _tool_names(agent: LlmAgent) -> set[str]:
    names = set()
    for t in agent.tools:
        names.add(getattr(t, "name", None) or getattr(t, "__name__", str(t)))
    return names


def test_multi_agent_topology_and_separation_of_duties():
    cfg = Settings(fast_model="gemini-3.8-flash", reasoning_model="gemini-3.1-pro-preview")
    adk_app = build_app(cfg)
    root = adk_app.root_agent

    assert isinstance(root, LlmAgent)
    assert root.name == "finops_coordinator"
    assert root.model.model == cfg.fast_model
    assert root.static_instruction == AGENT_CONSTITUTION
    assert _tool_names(root).isdisjoint(MUTATING_NAMES)

    by_name = {a.name: a for a in root.sub_agents}
    pipeline = by_name["full_audit_pipeline"]
    executor = by_name["remediation_executor_agent"]
    assert isinstance(pipeline, SequentialAgent)
    assert isinstance(executor, LlmAgent)
    assert executor.model.model == cfg.reasoning_model
    assert MUTATING_NAMES.issubset(_tool_names(executor))

    parallel, loop = pipeline.sub_agents
    assert isinstance(parallel, ParallelAgent)
    assert isinstance(loop, LoopAgent)
    assert loop.max_iterations == 2

    for collector in parallel.sub_agents:
        assert isinstance(collector, LlmAgent)
        assert collector.model.model == cfg.fast_model
        assert _tool_names(collector).isdisjoint(MUTATING_NAMES)

    strategist, critic = loop.sub_agents
    assert strategist.model.model == cfg.reasoning_model
    assert critic.model.model == cfg.reasoning_model
    assert "approve_remediation_plan" in _tool_names(critic)

    # App-level compaction, caching, resumability, and plugins.
    assert adk_app.events_compaction_config is not None
    assert adk_app.events_compaction_config.compaction_interval == 4
    assert adk_app.events_compaction_config.token_threshold == 12_000
    assert adk_app.context_cache_config is not None
    assert adk_app.resumability_config is not None
    assert adk_app.resumability_config.is_resumable is True
    assert {p.name for p in adk_app.plugins} == {
        "finops_observability_plugin",
        "reflect_retry_tool_plugin",
    }


def test_select_model_tier_flash_vs_pro():
    cfg = Settings()
    assert select_model_tier("List monitored projects", cfg).tier == "flash"
    assert select_model_tier("Run a full audit across all projects", cfg).tier == "pro"
    assert select_model_tier("Check spend", cfg, estimated_impact_usd=8000).tier == "pro"
    assert select_model_tier("Create alert", cfg, is_mutation=True).tier == "pro"


def test_runner_factory_and_hitl_helpers(tmp_path: Path):
    cfg = Settings(
        session_db_url=f"sqlite+aiosqlite:///{tmp_path / 's.db'}",
        memory_db_path=str(tmp_path / "m.db"),
        trace_exporter="none",
    )
    runner, obs = create_runner(cfg)
    assert runner.app_name == cfg.app_name
    assert obs.name == "finops_observability_plugin"

    fake_event = SimpleNamespace(
        content=types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        id="call-99",
                        name=CONFIRMATION_TOOL_NAME,
                        args={"originalFunctionCall": {"name": "apply_budget_cap_adjustment"}},
                    )
                )
            ],
        )
    )
    pending = extract_confirmation_requests(fake_event)
    assert len(pending) == 1 and pending[0].id == "call-99"

    resume_msg = build_confirmation_response("call-99", confirmed=True)
    fr = resume_msg.parts[0].function_response
    assert fr.id == "call-99"
    assert fr.response["confirmed"] is True
