"""Centralized, validated runtime configuration for FinOps & Quota Guardian."""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field

from finops_agent.secrets import SecretBackend, SecretProvider

load_dotenv(override=False)

SessionBackend = Literal["database", "vertex"]
MemoryBackend = Literal["sqlite", "vertex", "in_memory"]
TraceExporterMode = Literal["none", "console", "memory", "cloud_trace"]


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class Settings(BaseModel):
    """Typed application settings loaded from environment variables."""

    model_config = ConfigDict(frozen=True)

    app_name: str = "finops_quota_guardian"
    environment: str = Field(default="local", description="Deployment tier: local, staging, prod.")
    service_name: str = "cloud-finops-quota-agent"
    service_version: str = "0.1.0"

    # Google Cloud / Vertex AI
    use_vertex_ai: bool = True
    gcp_project_id: str | None = None
    # Gemini 3 models on Vertex AI require the global endpoint.
    gcp_location: str = "global"
    resource_region: str = "us-central1"
    agent_engine_id: str | None = None

    # Strategic Flash vs. Pro model routing (public Vertex AI model IDs)
    fast_model: str = "gemini-3.8-flash"
    reasoning_model: str = "gemini-3.1-pro-preview"

    # Persistent session & memory backends
    session_backend: SessionBackend = "database"
    session_db_url: str = "sqlite+aiosqlite:///./data/runtime/finops_sessions.db"
    memory_backend: MemoryBackend = "sqlite"
    memory_db_path: str = "./data/runtime/finops_memory.db"
    memory_sync_timeout_seconds: float = Field(default=10.0, gt=0)

    # Context compaction & caching
    compaction_interval: int = Field(default=4, ge=1)
    compaction_overlap: int = Field(default=1, ge=0)
    cache_min_tokens: int = Field(default=2048, ge=256)
    cache_ttl_seconds: int = Field(default=1800, ge=60)
    cache_intervals: int = Field(default=5, ge=1)
    max_tool_items_in_context: int = Field(default=20, ge=1)

    # Deterministic governance & HITL thresholds
    max_budget_multiplier: float = Field(default=2.0, gt=1.0)
    max_budget_cap_usd: float = Field(default=100_000.0, gt=0)
    max_quota_multiplier: float = Field(default=3.0, gt=1.0)
    auto_approve_quota_pct: float = Field(default=25.0, ge=0.0)
    change_freeze_active: bool = False

    # Observability
    log_level: str = "INFO"
    log_format: str = "json"
    trace_exporter: TraceExporterMode = "none"

    # Secret Manager (secret identifiers only — never secret values)
    secret_backend: SecretBackend = "auto"
    session_db_url_secret_id: str = "finops-session-db-url"
    webhook_token_secret_id: str = "finops-alert-webhook-token"

    @classmethod
    def from_env(cls) -> Settings:
        """Construct validated settings from process environment variables."""
        project = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip() or None
        if project == "your-gcp-project-id":
            project = None
        engine_id = os.getenv("FINOPS_AGENT_ENGINE_ID", "").strip() or None

        return cls(
            environment=os.getenv("FINOPS_ENV", "local").strip(),
            service_name=os.getenv("FINOPS_SERVICE_NAME", "cloud-finops-quota-agent").strip(),
            service_version=os.getenv("FINOPS_SERVICE_VERSION", "0.1.0").strip(),
            use_vertex_ai=_env_bool("GOOGLE_GENAI_USE_VERTEXAI", True),
            gcp_project_id=project,
            gcp_location=os.getenv("GOOGLE_CLOUD_LOCATION", "global").strip(),
            resource_region=os.getenv("FINOPS_RESOURCE_REGION", "us-central1").strip(),
            agent_engine_id=engine_id,
            fast_model=os.getenv("FINOPS_FAST_MODEL", "gemini-3.8-flash").strip(),
            reasoning_model=os.getenv("FINOPS_REASONING_MODEL", "gemini-3.1-pro-preview").strip(),
            session_backend=os.getenv("FINOPS_SESSION_BACKEND", "database").strip(),  # type: ignore[arg-type]
            session_db_url=os.getenv(
                "FINOPS_SESSION_DB_URL",
                "sqlite+aiosqlite:///./data/runtime/finops_sessions.db",
            ).strip(),
            memory_backend=os.getenv("FINOPS_MEMORY_BACKEND", "sqlite").strip(),  # type: ignore[arg-type]
            memory_db_path=os.getenv(
                "FINOPS_MEMORY_DB_PATH",
                "./data/runtime/finops_memory.db",
            ).strip(),
            compaction_interval=int(os.getenv("FINOPS_COMPACTION_INTERVAL", "4")),
            compaction_overlap=int(os.getenv("FINOPS_COMPACTION_OVERLAP", "1")),
            cache_min_tokens=int(os.getenv("FINOPS_CACHE_MIN_TOKENS", "2048")),
            cache_ttl_seconds=int(os.getenv("FINOPS_CACHE_TTL_SECONDS", "1800")),
            cache_intervals=int(os.getenv("FINOPS_CACHE_INTERVALS", "5")),
            max_budget_multiplier=float(os.getenv("FINOPS_MAX_BUDGET_MULTIPLIER", "2.0")),
            max_budget_cap_usd=float(os.getenv("FINOPS_MAX_BUDGET_CAP_USD", "100000")),
            max_quota_multiplier=float(os.getenv("FINOPS_MAX_QUOTA_MULTIPLIER", "3.0")),
            auto_approve_quota_pct=float(os.getenv("FINOPS_AUTO_APPROVE_QUOTA_PCT", "25.0")),
            change_freeze_active=_env_bool("FINOPS_CHANGE_FREEZE_ACTIVE", False),
            log_level=os.getenv("FINOPS_LOG_LEVEL", "INFO").strip(),
            log_format=os.getenv("FINOPS_LOG_FORMAT", "json").strip(),
            trace_exporter=os.getenv("FINOPS_TRACE_EXPORTER", "none").strip(),  # type: ignore[arg-type]
            secret_backend=os.getenv("FINOPS_SECRET_BACKEND", "auto").strip(),  # type: ignore[arg-type]
            session_db_url_secret_id=os.getenv(
                "FINOPS_SESSION_DB_URL_SECRET_ID", "finops-session-db-url"
            ).strip(),
            webhook_token_secret_id=os.getenv(
                "FINOPS_WEBHOOK_TOKEN_SECRET_ID", "finops-alert-webhook-token"
            ).strip(),
        )

    def build_secret_provider(self) -> SecretProvider:
        """Create a :class:`SecretProvider` configured for this environment."""
        return SecretProvider(
            backend=self.secret_backend,
            project_id=self.gcp_project_id,
        )

    def resolve_session_db_url(self, secret_provider: SecretProvider | None = None) -> str:
        """Resolve the session DB URL, preferring Secret Manager in non-local tiers."""
        if self.environment in {"staging", "prod"} or self.secret_backend == "secret_manager":
            provider = secret_provider or self.build_secret_provider()
            secret = provider.get_secret(
                secret_id=self.session_db_url_secret_id,
                env_var="FINOPS_SESSION_DB_URL",
                required=self.secret_backend == "secret_manager",
            )
            if secret is not None:
                return secret.get_secret_value()
        return self.session_db_url


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings."""
    return Settings.from_env()
