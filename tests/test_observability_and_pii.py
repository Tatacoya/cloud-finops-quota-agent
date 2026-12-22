"""Tests for active PII redaction, JSON logging, OTel tracing, and intent/outcome plugin."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from finops_agent.observability import (
    FinOpsObservabilityPlugin,
    classify_intent,
    configure_logging,
    configure_tracing,
    get_logger,
    get_memory_exporter,
    get_tracer,
    redact_text_with_report,
    redact_value,
    traced_span,
)


def test_pii_redaction_covers_all_categories_without_static_secrets():
    # Construct synthetic credential-shaped strings dynamically to avoid false-positive
    # static secret-scanner matches in source control.
    fake_gcp_key = "AIza" + ("A1b2C3d4E5" * 3) + "F6g7H"
    fake_jwt = "eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + "." + "c" * 14
    fake_card = "4111-1111-" + "1111-1111"  # classic Luhn-valid test number
    non_luhn = "4111-1111-1111-1112"
    fake_db = "postgresql+asyncpg://appuser:" + "Sup3rSecretPw" + "@10.20.30.40:5432/db"

    sample = (
        f"Email: alice.morgan@example.com, Phone: +1-555-014-8821, SSN: 123-45-6789, "
        f"Card: {fake_card}, NonCard: {non_luhn}, IP: 192.0.2.42, "
        f"Auth: Bearer tok_example_987654321, JWT: {fake_jwt}, Key: {fake_gcp_key}, DB: {fake_db}"
    )
    cleaned, report = redact_text_with_report(sample)

    for raw in (
        "alice.morgan@example.com",
        "555-014-8821",
        "123-45-6789",
        fake_card,
        "192.0.2.42",
        "tok_example_987654321",
        fake_jwt,
        fake_gcp_key,
        "Sup3rSecretPw",
    ):
        assert raw not in cleaned
    assert non_luhn in cleaned
    assert report.counts["email"] == 1
    assert report.counts["payment_card"] == 1
    assert report.counts["api_key"] == 1


def test_redact_value_masks_sensitive_keys_but_keeps_secret_id_metadata():
    payload = {
        "webhook_token": "should-be-masked",
        "webhook_token_secret_id": "finops-alert-webhook-token",
        "webhook_secret_configured": True,
        "nested": [{"owner": "dev@example.com", "password": "hidden"}],
    }
    cleaned = redact_value(payload)
    assert cleaned["webhook_token"] == "[REDACTED_SECRET]"
    assert cleaned["webhook_token_secret_id"] == "finops-alert-webhook-token"
    assert cleaned["webhook_secret_configured"] is True
    assert cleaned["nested"][0]["owner"] == "[REDACTED_EMAIL]"
    assert cleaned["nested"][0]["password"] == "[REDACTED_SECRET]"


def test_structured_json_logging_correlates_otel_trace_and_redacts():
    configure_tracing(exporter_mode="memory", set_global=False)
    buf = io.StringIO()
    configure_logging(level="INFO", log_format="json", gcp_project_id="demo-host-proj", stream=buf)
    log = get_logger("test")

    with traced_span("finops.test.root", {"contact": "ops@example.com"}):
        log.info(
            "Alert for ops@example.com",
            extra={"event_type": "unit_test", "api_key": "must-not-appear"},
        )

    line = buf.getvalue().strip().splitlines()[-1]
    parsed = json.loads(line)
    assert parsed["severity"] == "INFO"
    assert parsed["event_type"] == "unit_test"
    assert "ops@example.com" not in line
    assert "must-not-appear" not in line
    assert parsed["logging.googleapis.com/trace"].startswith("projects/demo-host-proj/traces/")
    assert len(parsed["span_id"]) == 16

    # Also verify RedactingSpanExporter scrubs raw span.set_attribute calls.
    tracer = get_tracer()
    with tracer.start_as_current_span("finops.test.raw") as raw_span:
        raw_span.set_attribute("user.email", "leak@example.com")
    exporter = get_memory_exporter()
    assert exporter is not None
    spans = {s.name: s for s in exporter.get_finished_spans()}
    assert spans["finops.test.raw"].attributes["user.email"] == "[REDACTED_EMAIL]"


async def test_observability_plugin_captures_intent_vs_outcome_and_spans():
    configure_tracing(exporter_mode="memory", set_global=False)
    plugin = FinOpsObservabilityPlugin()

    inv_ctx = SimpleNamespace(
        invocation_id="inv-42",
        session=SimpleNamespace(id="sess-42", state={}),
        user_content=types.Content(
            role="user",
            parts=[types.Part(text="Check budget for demo-checkout-prod (cc pm@example.com)")],
        ),
    )
    cb_ctx = SimpleNamespace(invocation_id="inv-42", agent_name="finops_coordinator", state={})
    tool_ctx = SimpleNamespace(
        invocation_id="inv-42",
        agent_name="finops_coordinator",
        function_call_id="fc-1",
        state={},
    )
    tool = SimpleNamespace(name="get_project_budget_status")

    await plugin.before_run_callback(invocation_context=inv_ctx)
    await plugin.before_model_callback(
        callback_context=cb_ctx, llm_request=LlmRequest(model="gemini-3.8-flash")
    )
    await plugin.after_model_callback(
        callback_context=cb_ctx,
        llm_response=LlmResponse(
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=120, candidates_token_count=45, cached_content_token_count=60
            )
        ),
    )
    # Simulate guided error followed by successful recovery.
    await plugin.before_tool_callback(
        tool=tool, tool_args={"project_id": "demo-wrong"}, tool_context=tool_ctx
    )
    await plugin.after_tool_callback(
        tool=tool,
        tool_args={"project_id": "demo-wrong"},
        tool_context=tool_ctx,
        result={"status": "error", "error_code": "PROJECT_NOT_FOUND"},
    )
    tool_ctx.function_call_id = "fc-2"
    await plugin.before_tool_callback(
        tool=tool, tool_args={"project_id": "demo-checkout-prod"}, tool_context=tool_ctx
    )
    await plugin.after_tool_callback(
        tool=tool,
        tool_args={"project_id": "demo-checkout-prod"},
        tool_context=tool_ctx,
        result={"status": "success"},
    )
    await plugin.after_run_callback(invocation_context=inv_ctx)

    assert len(plugin.records) == 1
    rec = plugin.records[0]
    assert rec.declared_intent == "budget_check"
    assert rec.target_projects == ["demo-checkout-prod"]
    assert "pm@example.com" not in rec.redacted_prompt_preview
    assert rec.actual_outcome == "fulfilled"
    assert rec.intent_outcome_aligned is True
    assert rec.input_tokens == 120 and rec.output_tokens == 45 and rec.cached_tokens == 60
    assert rec.trace_id is not None

    exporter = get_memory_exporter()
    assert exporter is not None
    span_names = {s.name for s in exporter.get_finished_spans()}
    assert {
        "finops.invocation",
        "finops.model.finops_coordinator",
        "finops.tool.get_project_budget_status",
    }.issubset(span_names)


def test_classify_intent_variants():
    assert classify_intent("Run a full audit across all projects") == "full_audit"
    assert classify_intent("Please increase quota for CPUS") == "quota_increase"
    assert classify_intent("Raise budget cap to 45000") == "budget_adjustment"
    assert classify_intent("Shut down idle VM") == "idle_shutdown"
    assert classify_intent("Why did spend spike yesterday?") == "anomaly_investigation"
