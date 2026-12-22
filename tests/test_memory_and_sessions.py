"""Tests for persistent DatabaseSessionService, SqliteMemoryService, and async sync."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.adk.events.event import Event
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.sessions import Session
from google.genai import types

from finops_agent.config import Settings
from finops_agent.memory import (
    SqliteMemoryService,
    build_memory_service,
    build_session_service,
    drain_pending_memory_tasks,
    schedule_async_memory_sync,
)
from finops_agent.tools.memory_tools import save_finops_preference, search_finops_memory


async def test_database_session_service_persists_across_instances(tmp_path: Path):
    db_file = tmp_path / "sessions.db"
    cfg = Settings(session_backend="database", session_db_url=f"sqlite+aiosqlite:///{db_file}")

    svc1 = build_session_service(cfg)
    created = await svc1.create_session(
        app_name=cfg.app_name,
        user_id="alice",
        session_id="sess-1",
        state={"user:preferences": {"global:default_alert_threshold_pct": "80"}},
    )
    assert created.id == "sess-1"

    # Re-open a brand-new service instance pointing at the same SQLite file.
    svc2 = build_session_service(cfg)
    loaded = await svc2.get_session(app_name=cfg.app_name, user_id="alice", session_id="sess-1")
    assert loaded is not None
    assert loaded.state["user:preferences"]["global:default_alert_threshold_pct"] == "80"


async def test_sqlite_memory_service_persists_redacts_and_isolates_users(tmp_path: Path):
    mem_path = str(tmp_path / "memory.db")
    mem1 = SqliteMemoryService(mem_path)

    session = Session(
        id="s-100",
        app_name="finops_quota_guardian",
        user_id="user-a",
        events=[
            Event(
                id="e-1",
                author="user",
                content=types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            text="Keep our Q4 change freeze window noted; contact owner@example.com."
                        )
                    ],
                ),
            )
        ],
    )
    await mem1.add_session_to_memory(session)
    await mem1.add_memory(
        app_name="finops_quota_guardian",
        user_id="user-a",
        memories=[
            MemoryEntry(
                id="pref:global:threshold",
                author="user",
                content=types.Content(
                    role="user",
                    parts=[types.Part(text="Preferred alert threshold is 75 percent.")],
                ),
            )
        ],
    )

    # New instance simulates process restart.
    mem2 = SqliteMemoryService(mem_path)
    found = await mem2.search_memory(
        app_name="finops_quota_guardian", user_id="user-a", query="change freeze"
    )
    assert len(found.memories) == 1
    text = found.memories[0].content.parts[0].text
    assert "owner@example.com" not in text
    assert "[REDACTED_EMAIL]" in text

    # Strict user isolation: user-b must never see user-a's memories.
    other = await mem2.search_memory(
        app_name="finops_quota_guardian", user_id="user-b", query="change freeze"
    )
    assert other.memories == []


async def test_memory_tools_roundtrip(tmp_path: Path):
    mem = SqliteMemoryService(str(tmp_path / "prefs.db"))
    state: dict = {}

    async def _add_memory(*, memories, custom_metadata=None):
        await mem.add_memory(
            app_name="finops_quota_guardian",
            user_id="u1",
            memories=memories,
            custom_metadata=custom_metadata,
        )

    async def _search_memory(*, query):
        return await mem.search_memory(app_name="finops_quota_guardian", user_id="u1", query=query)

    ctx = SimpleNamespace(state=state, add_memory=_add_memory, search_memory=_search_memory)
    saved = await save_finops_preference(
        "escalation_note",
        "Ping finops-slack (not lead@example.com) above 85%",
        scope="demo-checkout-prod",
        tool_context=ctx,
    )
    assert saved["status"] == "success"
    assert saved["pii_redactions_applied"] == 1
    assert "lead@example.com" not in saved["stored_value"]

    res = await search_finops_memory("escalation_note finops-slack", tool_context=ctx)
    assert res["match_count"] == 1
    assert "lead@example.com" not in res["memories"][0]["text"]


async def test_schedule_async_memory_sync_non_blocking_and_error_isolated():
    called = asyncio.Event()

    async def _ok_sync():
        await asyncio.sleep(0.01)
        called.set()

    async def _failing_sync():
        raise RuntimeError("simulated transient memory backend outage")

    ctx_ok = SimpleNamespace(
        invocation_id="inv-ok", agent_name="finops_coordinator", add_session_to_memory=_ok_sync
    )
    ctx_fail = SimpleNamespace(
        invocation_id="inv-fail",
        agent_name="finops_coordinator",
        add_session_to_memory=_failing_sync,
    )

    assert await schedule_async_memory_sync(ctx_ok) is None
    assert await schedule_async_memory_sync(ctx_fail) is None
    # Callback returns immediately before the background task finishes.
    assert not called.is_set()

    drained = await drain_pending_memory_tasks(timeout_seconds=2.0)
    assert drained >= 2
    assert called.is_set()


def test_vertex_backends_require_project_and_engine_id():
    cfg = Settings(session_backend="vertex", memory_backend="vertex")
    with pytest.raises(ValueError, match="FINOPS_AGENT_ENGINE_ID"):
        build_session_service(cfg)
    with pytest.raises(ValueError, match="FINOPS_AGENT_ENGINE_ID"):
        build_memory_service(cfg)
