"""CLI and programmatic runner with persistent sessions, memory, and HITL resume."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from google.adk.runners import Runner
from google.adk.tools.tool_confirmation import ToolConfirmation
from google.genai import types

from finops_agent.agent import build_app
from finops_agent.config import Settings, get_settings
from finops_agent.memory import (
    build_memory_service,
    build_session_service,
    drain_pending_memory_tasks,
)
from finops_agent.observability import (
    FinOpsObservabilityPlugin,
    configure_logging,
    configure_tracing,
)
from finops_agent.schemas import export_tool_json_schemas
from finops_agent.tools import (
    check_regional_quota_utilization,
    detect_cost_anomalies,
    get_project_budget_status,
    list_idle_compute_resources,
    list_monitored_projects,
    requires_quota_approval,
)

CONFIRMATION_TOOL_NAME = "adk_request_confirmation"


def create_runner(
    settings: Settings | None = None,
) -> tuple[Runner, FinOpsObservabilityPlugin]:
    """Create a configured ADK ``Runner`` with persistent sessions, memory, and telemetry."""
    cfg = settings or get_settings()
    configure_logging(
        level=cfg.log_level,
        log_format=cfg.log_format,
        service_name=cfg.service_name,
        service_version=cfg.service_version,
        environment=cfg.environment,
        gcp_project_id=cfg.gcp_project_id,
    )
    configure_tracing(
        exporter_mode=cfg.trace_exporter,
        service_name=cfg.service_name,
        service_version=cfg.service_version,
        environment=cfg.environment,
        gcp_project_id=cfg.gcp_project_id,
    )
    obs_plugin = FinOpsObservabilityPlugin()
    adk_app = build_app(cfg, observability_plugin=obs_plugin)
    session_service = build_session_service(cfg)
    memory_service = build_memory_service(cfg)
    runner = Runner(
        app=adk_app,
        session_service=session_service,
        memory_service=memory_service,
        auto_create_session=True,
    )
    return runner, obs_plugin


def extract_confirmation_requests(event: Any) -> list[types.FunctionCall]:
    """Extract pending ADK HITL ``adk_request_confirmation`` function calls from an event."""
    calls: list[types.FunctionCall] = []
    content = getattr(event, "content", None)
    if not content or not content.parts:
        return calls
    for part in content.parts:
        fc = getattr(part, "function_call", None)
        if fc is not None and fc.name == CONFIRMATION_TOOL_NAME:
            calls.append(fc)
    return calls


def build_confirmation_response(
    function_call_id: str,
    *,
    confirmed: bool,
    payload: dict[str, Any] | None = None,
) -> types.Content:
    """Build the ``types.Content`` message resuming a paused HITL tool call."""
    confirmation = ToolConfirmation(confirmed=confirmed, payload=payload)
    return types.Content(
        role="user",
        parts=[
            types.Part(
                function_response=types.FunctionResponse(
                    id=function_call_id,
                    name=CONFIRMATION_TOOL_NAME,
                    response=confirmation.model_dump(exclude_none=True),
                )
            )
        ],
    )


async def run_turn(
    runner: Runner,
    *,
    user_id: str,
    session_id: str,
    prompt: str,
    auto_decision: bool | None = None,
) -> str:
    """Execute one user turn, interactively handling any HITL confirmation pause."""
    new_message = types.Content(role="user", parts=[types.Part(text=prompt)])
    invocation_id: str | None = None
    final_chunks: list[str] = []

    while True:
        pending_confirmations: list[types.FunctionCall] = []
        async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=new_message,
            invocation_id=invocation_id,
        ):
            invocation_id = getattr(event, "invocation_id", invocation_id)
            pending_confirmations.extend(extract_confirmation_requests(event))
            if event.is_final_response() and event.content and event.content.parts:
                for part in event.content.parts:
                    if getattr(part, "text", None):
                        final_chunks.append(part.text)

        if not pending_confirmations:
            break

        # Pause and ask the human operator for each requested confirmation.
        response_parts: list[types.Part] = []
        for fc in pending_confirmations:
            print("\n[HITL APPROVAL REQUIRED]", json.dumps(fc.args or {}, indent=2))
            if auto_decision is None:
                answer = input("Approve this simulated action? [y/N]: ").strip().lower()
                approved = answer in {"y", "yes"}
            else:
                approved = auto_decision
                print(f"Auto-decision applied: {'APPROVED' if approved else 'REJECTED'}")
            resp_content = build_confirmation_response(fc.id or "", confirmed=approved)
            response_parts.extend(resp_content.parts or [])

        new_message = types.Content(role="user", parts=response_parts)

    await drain_pending_memory_tasks()
    return "\n".join(final_chunks).strip()


def run_offline_demo() -> None:
    """Run a deterministic, zero-credential walkthrough of the synthetic portfolio."""
    print("=== FinOps & Quota Guardian — Offline Synthetic Demo ===")
    portfolio = list_monitored_projects()
    print(f"\nMonitored projects ({portfolio['total_count']}):")
    for proj in portfolio["projects"]:
        print(
            f"  - {proj['project_id']:22s} [{proj['environment']:7s}] "
            f"${proj['mtd_spend_usd']:>9,.2f} / ${proj['monthly_budget_usd']:>9,.2f} "
            f"({proj['utilization_pct']:>6.2f}%) -> {proj['health']}"
        )

    print("\nTop anomaly in demo-analytics-prod:")
    print(json.dumps(detect_cost_anomalies("demo-analytics-prod"), indent=2))

    print("\nCritical quotas (>= 90%) in demo-checkout-prod:")
    print(
        json.dumps(
            check_regional_quota_utilization("demo-checkout-prod", min_utilization_pct=90), indent=2
        )
    )

    print("\nIdle resources in demo-checkout-prod (note protected DR standby):")
    print(json.dumps(list_idle_compute_resources("demo-checkout-prod"), indent=2))

    print("\nGuided recovery error example (unknown project):")
    print(json.dumps(get_project_budget_status("demo-does-not-exist"), indent=2))

    print(
        "\nHITL check — raise demo-checkout-prod CPUS 500 -> 650 requires human approval?:",
        requires_quota_approval(
            project_id="demo-checkout-prod",
            region="us-central1",
            metric="CPUS",
            requested_limit=650,
        ),
    )


async def _async_main(args: argparse.Namespace) -> int:
    runner, obs_plugin = create_runner()
    auto_decision = True if args.approve_hitl else (False if args.reject_hitl else None)

    if args.prompt:
        reply = await run_turn(
            runner,
            user_id=args.user_id,
            session_id=args.session_id,
            prompt=args.prompt,
            auto_decision=auto_decision,
        )
        print(f"\n{reply}\n")
        if obs_plugin.records:
            last = obs_plugin.records[-1]
            print(
                f"[Telemetry] intent={last.declared_intent} outcome={last.actual_outcome} "
                f"aligned={last.intent_outcome_aligned} latency_ms={last.total_latency_ms}"
            )
        return 0

    print("FinOps & Quota Guardian interactive CLI (type 'exit' to quit).")
    while True:
        try:
            prompt = input("\nYou> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not prompt or prompt.lower() in {"exit", "quit"}:
            break
        reply = await run_turn(
            runner,
            user_id=args.user_id,
            session_id=args.session_id,
            prompt=prompt,
            auto_decision=auto_decision,
        )
        print(f"\nAgent> {reply}")
    await drain_pending_memory_tasks()
    return 0


def main() -> None:
    """CLI entrypoint for ``finops-agent``."""
    parser = argparse.ArgumentParser(description="FinOps & Quota Guardian (Google ADK)")
    parser.add_argument("--prompt", help="Run a single prompt against Vertex AI.")
    parser.add_argument("--user-id", default="demo-operator", help="Session user identifier.")
    parser.add_argument("--session-id", default="demo-session-1", help="Persistent session ID.")
    parser.add_argument(
        "--offline-demo",
        action="store_true",
        help="Run a deterministic walkthrough of the synthetic tools with no GCP credentials.",
    )
    parser.add_argument(
        "--export-schemas",
        metavar="PATH",
        help="Write explicit JSON Schemas for all tools to PATH and exit.",
    )
    hitl_group = parser.add_mutually_exclusive_group()
    hitl_group.add_argument(
        "--approve-hitl", action="store_true", help="Approve HITL prompts (non-interactive demo)."
    )
    hitl_group.add_argument(
        "--reject-hitl", action="store_true", help="Reject HITL prompts (non-interactive demo)."
    )
    args = parser.parse_args()

    if args.export_schemas:
        out_path = Path(args.export_schemas)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(export_tool_json_schemas(), indent=2) + "\n", encoding="utf-8"
        )
        print(f"Exported tool JSON schemas to {out_path}")
        return

    if args.offline_demo:
        run_offline_demo()
        return

    sys.exit(asyncio.run(_async_main(args)))


if __name__ == "__main__":
    main()
