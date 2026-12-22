"""Shared pytest fixtures ensuring isolated, offline, deterministic runs."""

from __future__ import annotations

import pytest

from finops_agent.config import get_settings
from finops_agent.data import STORE
from finops_agent.observability.logging import clear_log_context


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch):
    """Reset the synthetic store, cached settings, and GCP env vars around each test."""
    monkeypatch.setenv("FINOPS_ENV", "local")
    monkeypatch.setenv("FINOPS_SECRET_BACKEND", "env")
    monkeypatch.setenv("FINOPS_CHANGE_FREEZE_ACTIVE", "false")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("FINOPS_ALERT_WEBHOOK_TOKEN", raising=False)
    get_settings.cache_clear()
    STORE.reset()
    clear_log_context()
    yield
    STORE.reset()
    get_settings.cache_clear()
    clear_log_context()
