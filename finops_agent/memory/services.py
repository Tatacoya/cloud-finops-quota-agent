"""Persistent session and async long-term memory services for ADK.

Supports:
- Sessions: ``DatabaseSessionService`` (SQLite locally / Cloud SQL PostgreSQL in
  production) and ``VertexAiSessionService`` (managed Agent Runtime).
- Long-term memory: ``SqliteMemoryService`` (persistent async local backend with
  PII redaction on write), ``VertexAiMemoryBankService`` (managed Vertex AI
  Memory Bank in production), and ``InMemoryMemoryService`` (ephemeral tests).
- Non-blocking async memory sync: ``schedule_async_memory_sync`` schedules
  ``callback_context.add_session_to_memory()`` on the event loop with timeout
  and error isolation so user-facing latency is never blocked by memory writes.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite
from google.adk.agents.callback_context import CallbackContext
from google.adk.memory import (
    BaseMemoryService,
    InMemoryMemoryService,
    VertexAiMemoryBankService,
)
from google.adk.memory.base_memory_service import SearchMemoryResponse
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.sessions import (
    BaseSessionService,
    DatabaseSessionService,
    Session,
    VertexAiSessionService,
)
from google.genai import types

from finops_agent.config import Settings
from finops_agent.observability.logging import get_logger
from finops_agent.observability.pii import redact_text, redact_value
from finops_agent.observability.tracing import traced_span
from finops_agent.secrets import SecretProvider

logger = get_logger("memory")

_TOKEN_RE = re.compile(r"[a-z0-9_.-]{2,}")
_PENDING_MEMORY_TASKS: set[asyncio.Task[None]] = set()


def _ensure_sqlite_parent(db_path_or_url: str) -> None:
    """Create parent directories for file-backed SQLite paths/URLs."""
    raw = db_path_or_url
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :]
            break
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        return
    Path(raw).expanduser().parent.mkdir(parents=True, exist_ok=True)


def _extract_content_text(content: types.Content | None) -> str:
    if not content or not content.parts:
        return ""
    return " ".join(p.text for p in content.parts if getattr(p, "text", None)).strip()


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


class SqliteMemoryService(BaseMemoryService):
    """Async, persistent, PII-redacting ``BaseMemoryService`` backed by SQLite."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._init_lock = asyncio.Lock()
        self._initialized = False

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            _ensure_sqlite_parent(self.db_path)
            async with aiosqlite.connect(self.db_path) as conn:
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS finops_memories (
                        id TEXT PRIMARY KEY,
                        app_name TEXT NOT NULL,
                        user_id TEXT NOT NULL,
                        session_id TEXT,
                        author TEXT,
                        content_text TEXT NOT NULL,
                        custom_metadata TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                await conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_finops_memories_scope
                    ON finops_memories (app_name, user_id, created_at DESC)
                    """
                )
                await conn.commit()
            self._initialized = True

    async def add_session_to_memory(self, session: Session) -> None:
        """Persist PII-redacted text events from an ADK session asynchronously."""
        await self._ensure_initialized()
        rows: list[tuple[str, str, str, str, str, str, str, str]] = []
        now_iso = datetime.now(tz=UTC).isoformat()

        for event in session.events or []:
            text = _extract_content_text(getattr(event, "content", None))
            if not text:
                continue
            redacted = redact_text(text)
            event_id = getattr(event, "id", None) or uuid.uuid4().hex
            row_id = f"{session.id}:{event_id}"
            author = getattr(event, "author", None) or "unknown"
            ts_raw = getattr(event, "timestamp", None)
            ts_iso = (
                datetime.fromtimestamp(float(ts_raw), tz=UTC).isoformat()
                if isinstance(ts_raw, (int, float)) and ts_raw > 0
                else now_iso
            )
            metadata = json.dumps({"source": "session_event", "session_id": session.id})
            rows.append(
                (
                    row_id,
                    session.app_name,
                    session.user_id,
                    session.id,
                    author,
                    redacted,
                    metadata,
                    ts_iso,
                )
            )

        if not rows:
            return

        async with aiosqlite.connect(self.db_path) as conn:
            await conn.executemany(
                """
                INSERT OR IGNORE INTO finops_memories
                (id, app_name, user_id, session_id, author, content_text, custom_metadata, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            await conn.commit()

    async def add_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        memories: Sequence[MemoryEntry],
        custom_metadata: Mapping[str, object] | None = None,
    ) -> None:
        """Persist explicit ``MemoryEntry`` records (e.g., user FinOps preferences)."""
        await self._ensure_initialized()
        now_iso = datetime.now(tz=UTC).isoformat()
        base_meta = dict(custom_metadata or {})
        rows: list[tuple[str, str, str, str | None, str, str, str, str]] = []

        for entry in memories:
            text = _extract_content_text(entry.content)
            if not text:
                continue
            merged_meta = redact_value({**base_meta, **(entry.custom_metadata or {})})
            rows.append(
                (
                    entry.id or f"mem-{uuid.uuid4().hex}",
                    app_name,
                    user_id,
                    None,
                    entry.author or "user",
                    redact_text(text),
                    json.dumps(merged_meta, default=str),
                    entry.timestamp or now_iso,
                )
            )

        if not rows:
            return

        async with aiosqlite.connect(self.db_path) as conn:
            await conn.executemany(
                """
                INSERT OR REPLACE INTO finops_memories
                (id, app_name, user_id, session_id, author, content_text, custom_metadata, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            await conn.commit()

    async def search_memory(
        self, *, app_name: str, user_id: str, query: str
    ) -> SearchMemoryResponse:
        """Search persisted memories scoped strictly to ``(app_name, user_id)``."""
        await self._ensure_initialized()
        query_tokens = _tokenize(query)
        if not query_tokens:
            return SearchMemoryResponse(memories=[])

        async with aiosqlite.connect(self.db_path) as conn:
            cursor = await conn.execute(
                """
                SELECT id, author, content_text, custom_metadata, created_at
                FROM finops_memories
                WHERE app_name = ? AND user_id = ?
                ORDER BY created_at DESC
                LIMIT 200
                """,
                (app_name, user_id),
            )
            fetched = await cursor.fetchall()

        scored: list[tuple[int, str, MemoryEntry]] = []
        for row_id, author, content_text, meta_json, created_at in fetched:
            doc_tokens = _tokenize(content_text)
            overlap = len(query_tokens & doc_tokens)
            if overlap == 0:
                continue
            try:
                meta: dict[str, Any] = json.loads(meta_json) if meta_json else {}
            except json.JSONDecodeError:
                meta = {}
            entry = MemoryEntry(
                id=row_id,
                author=author,
                timestamp=created_at,
                custom_metadata=meta,
                content=types.Content(
                    role="user" if author == "user" else "model",
                    parts=[types.Part(text=content_text)],
                ),
            )
            scored.append((overlap, created_at, entry))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return SearchMemoryResponse(memories=[item[2] for item in scored[:10]])


def build_session_service(
    settings: Settings,
    *,
    secret_provider: SecretProvider | None = None,
) -> BaseSessionService:
    """Instantiate the configured persistent ADK session service."""
    if settings.session_backend == "vertex":
        if not settings.gcp_project_id or not settings.agent_engine_id:
            raise ValueError(
                "FINOPS_SESSION_BACKEND=vertex requires GOOGLE_CLOUD_PROJECT and "
                "FINOPS_AGENT_ENGINE_ID."
            )
        return VertexAiSessionService(
            project=settings.gcp_project_id,
            location=settings.resource_region,
            agent_engine_id=settings.agent_engine_id,
        )

    db_url = settings.resolve_session_db_url(secret_provider=secret_provider)
    if db_url.startswith("sqlite"):
        _ensure_sqlite_parent(db_url)
    return DatabaseSessionService(db_url=db_url)


def build_memory_service(settings: Settings) -> BaseMemoryService:
    """Instantiate the configured ADK long-term memory service."""
    if settings.memory_backend == "vertex":
        if not settings.gcp_project_id or not settings.agent_engine_id:
            raise ValueError(
                "FINOPS_MEMORY_BACKEND=vertex requires GOOGLE_CLOUD_PROJECT and "
                "FINOPS_AGENT_ENGINE_ID."
            )
        return VertexAiMemoryBankService(
            project=settings.gcp_project_id,
            location=settings.resource_region,
            agent_engine_id=settings.agent_engine_id,
        )
    if settings.memory_backend == "in_memory":
        return InMemoryMemoryService()
    return SqliteMemoryService(db_path=settings.memory_db_path)


async def _sync_session_memory_task(
    callback_context: CallbackContext,
    *,
    timeout_seconds: float,
) -> None:
    """Background coroutine syncing the completed turn into long-term memory."""
    with traced_span(
        "finops.memory.async_sync",
        attributes={
            "finops.invocation_id": callback_context.invocation_id,
            "gen_ai.agent.name": callback_context.agent_name,
        },
    ):
        try:
            await asyncio.wait_for(
                callback_context.add_session_to_memory(),
                timeout=timeout_seconds,
            )
            logger.info(
                "Async session memory sync completed",
                extra={
                    "event_type": "memory_sync_completed",
                    "agent_name": callback_context.agent_name,
                },
            )
        except ValueError as exc:
            # ADK raises ValueError when a Runner is created without a memory_service.
            logger.debug(
                "Skipping memory sync because no memory service is configured",
                extra={"event_type": "memory_sync_skipped", "reason": str(exc)},
            )
        except TimeoutError:
            logger.warning(
                "Async session memory sync timed out",
                extra={
                    "event_type": "memory_sync_timeout",
                    "timeout_seconds": timeout_seconds,
                },
            )
        except Exception as exc:
            logger.warning(
                "Async session memory sync failed without impacting user response",
                extra={
                    "event_type": "memory_sync_failed",
                    "error_type": type(exc).__name__,
                },
            )


async def schedule_async_memory_sync(
    callback_context: CallbackContext,
    *,
    timeout_seconds: float = 10.0,
) -> types.Content | None:
    """ADK ``after_agent_callback`` launching non-blocking background memory persistence."""
    task = asyncio.create_task(
        _sync_session_memory_task(callback_context, timeout_seconds=timeout_seconds),
        name=f"finops-memory-sync-{callback_context.invocation_id}",
    )
    _PENDING_MEMORY_TASKS.add(task)
    task.add_done_callback(_PENDING_MEMORY_TASKS.discard)
    return None


async def drain_pending_memory_tasks(timeout_seconds: float = 5.0) -> int:
    """Await all in-flight background memory sync tasks during graceful shutdown."""
    if not _PENDING_MEMORY_TASKS:
        return 0
    pending = list(_PENDING_MEMORY_TASKS)
    done, still_pending = await asyncio.wait(pending, timeout=timeout_seconds)
    for task in still_pending:
        task.cancel()
    return len(done)
