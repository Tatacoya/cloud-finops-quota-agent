"""Async long-term memory tools for storing and recalling FinOps preferences."""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from typing import Any

from google.adk.memory.memory_entry import MemoryEntry
from google.adk.tools import ToolContext
from google.genai import types
from pydantic import ValidationError

from finops_agent.observability.pii import redact_text_with_report
from finops_agent.observability.tracing import traced_span
from finops_agent.schemas import (
    SavePreferenceInput,
    SavePreferenceOutput,
    SearchMemoryInput,
    SearchMemoryOutput,
    ToolErrorResponse,
)
from finops_agent.tools.read_tools import _validation_error


async def save_finops_preference(
    key: str,
    value: str,
    scope: str = "global",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Asynchronously persist a user's FinOps preference across sessions.

    Use this tool when the user asks you to remember a recurring rule or
    preference such as a default alert threshold, preferred maintenance window,
    reporting currency/format, or an upcoming change-freeze window. Values are
    actively scrubbed for PII and credentials before being written to session
    state and the configured long-term memory service (SQLite or Vertex AI
    Memory Bank).

    Side effects: Updates ``user:preferences`` state and writes to long-term memory.

    Args:
        key: Lowercase identifier (letters, digits, ``_``, ``.``, ``-``), e.g.
            ``"default_alert_threshold_pct"`` or ``"change_freeze_note"``.
        value: Concise preference value (1-300 chars).
        scope: Optional project ID or ``"global"`` (default ``"global"``).

    Returns:
        JSON dict matching ``SavePreferenceOutput`` with ``stored_value`` and
        ``pii_redactions_applied``.
    """
    with traced_span(
        "finops.memory.save_preference", {"finops.pref_key": key, "finops.scope": scope}
    ):
        try:
            parsed = SavePreferenceInput(
                key=key.strip().lower(),
                value=value.strip(),
                scope=scope.strip().lower() or "global",
            )
        except ValidationError as exc:
            return _validation_error(
                exc,
                {"key": "default_alert_threshold_pct", "value": "80", "scope": "global"},
            )

        clean_value, report = redact_text_with_report(parsed.value)
        if tool_context is not None:
            prefs = dict(tool_context.state.get("user:preferences", {}))
            prefs[f"{parsed.scope}:{parsed.key}"] = clean_value
            tool_context.state["user:preferences"] = prefs

            entry = MemoryEntry(
                id=f"pref:{parsed.scope}:{parsed.key}",
                author="user",
                timestamp=datetime.now(tz=UTC).isoformat(),
                custom_metadata={"type": "preference", "scope": parsed.scope, "key": parsed.key},
                content=types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            text=f"FinOps preference [{parsed.scope}] {parsed.key} = {clean_value}"
                        )
                    ],
                ),
            )
            # Fallback when running without an explicit add_memory-capable backend;
            # user-scoped session state and after_agent_callback still retain it.
            with contextlib.suppress(ValueError, NotImplementedError):
                await tool_context.add_memory(memories=[entry])

        return SavePreferenceOutput(
            key=parsed.key,
            scope=parsed.scope,
            stored_value=clean_value,
            pii_redactions_applied=report.total,
        ).model_dump()


async def search_finops_memory(
    query: str,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Asynchronously search long-term memory for prior FinOps preferences and notes.

    Use this tool when the user references earlier decisions, saved thresholds,
    freeze windows, or prior session context ("what did I ask you to remember?").

    Side effects: None (read-only, scoped strictly to the current user and app).

    Args:
        query: Short natural-language search query (2-200 chars), e.g.
            ``"alert threshold"`` or ``"change freeze"``.

    Returns:
        JSON dict matching ``SearchMemoryOutput`` containing ``match_count`` and
        up to 10 redacted ``memories``.
    """
    with traced_span("finops.memory.search", {"finops.query_len": len(query or "")}):
        try:
            parsed = SearchMemoryInput(query=query.strip())
        except ValidationError as exc:
            return _validation_error(exc, {"query": "alert threshold"})

        if tool_context is None:
            return ToolErrorResponse(
                error_code="MEMORY_CONTEXT_UNAVAILABLE",
                message="search_finops_memory requires an active ADK ToolContext.",
                retryable=False,
                suggested_action="Proceed using current session context and inform the user.",
            ).model_dump()

        matches: list[dict[str, Any]] = []
        try:
            response = await tool_context.search_memory(query=parsed.query)
            for entry in response.memories:
                text = " ".join(
                    p.text for p in (entry.content.parts or []) if getattr(p, "text", None)
                ).strip()
                matches.append(
                    {
                        "id": entry.id,
                        "author": entry.author,
                        "timestamp": entry.timestamp,
                        "text": text,
                        "metadata": entry.custom_metadata or {},
                    }
                )
        except ValueError:
            # No memory service attached to the runner; fall back to user:preferences state.
            prefs = tool_context.state.get("user:preferences", {}) or {}
            q_lower = parsed.query.lower()
            for pref_key, pref_val in prefs.items():
                if q_lower in pref_key.lower() or q_lower in str(pref_val).lower():
                    matches.append({"id": f"state:{pref_key}", "text": f"{pref_key} = {pref_val}"})

        return SearchMemoryOutput(
            query=parsed.query,
            match_count=len(matches),
            memories=matches[:10],
        ).model_dump()
