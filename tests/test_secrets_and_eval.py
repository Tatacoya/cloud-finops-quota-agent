"""Tests for Secret Manager integration, golden-dataset evals, hygiene, and IaC files."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from eval.run_eval import DEFAULT_CONFIG, DEFAULT_EVALSET, run_offline_eval
from finops_agent.config import Settings
from finops_agent.secrets import SecretProvider, SecretResolutionError
from scripts.check_hygiene import scan_repository

REPO_ROOT = Path(__file__).resolve().parent.parent


class _FakeSecretManagerClient:
    def __init__(self, values: dict[str, str]):
        self.values = values
        self.calls = 0

    def access_secret_version(self, request: dict[str, str]):
        self.calls += 1
        name = request["name"]
        if name not in self.values:
            raise KeyError(name)
        return SimpleNamespace(payload=SimpleNamespace(data=self.values[name].encode("utf-8")))


def test_secret_provider_reads_secret_manager_caches_and_masks_repr():
    resource = "projects/demo-proj/secrets/finops-alert-webhook-token/versions/latest"
    client = _FakeSecretManagerClient({resource: "runtime-only-value-12345"})
    provider = SecretProvider(
        backend="secret_manager",
        project_id="demo-proj",
        cache_ttl_seconds=60,
        client=client,
    )

    first = provider.get_secret(secret_id="finops-alert-webhook-token", required=True)
    second = provider.get_secret(secret_id="finops-alert-webhook-token", required=True)
    assert first is not None and second is not None
    assert "runtime-only-value-12345" not in repr(first)
    assert "runtime-only-value-12345" not in str(first)
    assert first.get_secret_value() == "runtime-only-value-12345"
    assert client.calls == 1  # Cached on second read.


def test_secret_provider_never_uses_hardcoded_fallback():
    provider = SecretProvider(backend="env", project_id=None)
    assert provider.get_secret(secret_id="missing", env_var="UNSET_VAR_XYZ") is None
    with pytest.raises(SecretResolutionError):
        provider.get_secret(secret_id="missing", env_var="UNSET_VAR_XYZ", required=True)


def test_settings_resolves_session_db_url_from_secret_manager_in_prod():
    resource = "projects/demo-proj/secrets/finops-session-db-url/versions/latest"
    client = _FakeSecretManagerClient({resource: "sqlite+aiosqlite:///:memory:"})
    provider = SecretProvider(backend="secret_manager", project_id="demo-proj", client=client)
    cfg = Settings(environment="prod", gcp_project_id="demo-proj", secret_backend="secret_manager")
    assert cfg.resolve_session_db_url(secret_provider=provider) == "sqlite+aiosqlite:///:memory:"


async def test_offline_golden_eval_passes_all_cases():
    report = await run_offline_eval(DEFAULT_EVALSET, DEFAULT_CONFIG)
    assert report["total_cases"] == 10
    assert report["passed_cases"] == 10
    assert report["pass_rate"] == 1.0
    assert report["uncovered_eval_ids"] == []


def test_repo_hygiene_and_iac_artifacts():
    assert scan_repository() == []

    # Verify YAML files parse cleanly.
    for rel in (".github/workflows/ci.yml", "agents-cli-manifest.yaml"):
        parsed = yaml.safe_load((REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert isinstance(parsed, dict), rel

    # Verify Terraform files exist, balance braces, and avoid public allUsers bindings.
    tf_dir = REPO_ROOT / "terraform"
    tf_files = sorted(tf_dir.glob("*.tf"))
    assert {f.name for f in tf_files} == {"main.tf", "outputs.tf", "variables.tf", "versions.tf"}
    for tf in tf_files:
        text = tf.read_text(encoding="utf-8")
        assert text.count("{") == text.count("}"), f"Unbalanced braces in {tf.name}"
        assert "allUsers" not in text
        assert "allAuthenticatedUsers" not in text
        assert "google_secret_manager_secret_version" not in text
