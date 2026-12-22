"""Runtime secret resolution backed by Google Cloud Secret Manager.

Secrets are wrapped in :class:`pydantic.SecretStr` so they cannot be leaked via
``repr()``, ``str()``, or structured logs. There are intentionally NO hardcoded
fallback credentials anywhere in this module.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import SecretStr

from finops_agent.observability.logging import get_logger

logger = get_logger("secrets")

SecretBackend = Literal["auto", "secret_manager", "env"]


class SecretResolutionError(RuntimeError):
    """Raised when a required secret cannot be loaded from the configured backend."""


class _SecretPayload(Protocol):
    data: bytes


class _AccessSecretResponse(Protocol):
    payload: _SecretPayload


class SecretManagerClientProtocol(Protocol):
    """Minimal protocol for Google Cloud ``SecretManagerServiceClient`` (for DI/testing)."""

    def access_secret_version(self, request: dict[str, str]) -> _AccessSecretResponse: ...


@dataclass
class _CachedSecret:
    value: SecretStr
    expires_at: float


class SecretProvider:
    """Loads secrets from environment bindings or Google Cloud Secret Manager."""

    def __init__(
        self,
        *,
        backend: SecretBackend = "auto",
        project_id: str | None = None,
        cache_ttl_seconds: int = 300,
        client: SecretManagerClientProtocol | None = None,
    ) -> None:
        self.backend = backend
        self.project_id = project_id
        self.cache_ttl_seconds = max(0, cache_ttl_seconds)
        self._client = client
        self._cache: dict[str, _CachedSecret] = {}

    def _get_client(self) -> SecretManagerClientProtocol:
        if self._client is None:
            from google.cloud import secretmanager

            self._client = secretmanager.SecretManagerServiceClient()
        return self._client

    def _read_from_secret_manager(self, secret_id: str, version: str = "latest") -> SecretStr:
        if not self.project_id or self.project_id == "your-gcp-project-id":
            raise SecretResolutionError(
                f"Cannot read secret '{secret_id}' from Secret Manager: "
                "GOOGLE_CLOUD_PROJECT is not configured."
            )
        resource_name = f"projects/{self.project_id}/secrets/{secret_id}/versions/{version}"
        try:
            response = self._get_client().access_secret_version(request={"name": resource_name})
        except Exception as exc:
            logger.warning(
                "Secret Manager lookup failed",
                extra={
                    "event_type": "secret_lookup_failed",
                    "target_secret_id": secret_id,
                    "target_secret_version": version,
                    "error_type": type(exc).__name__,
                },
            )
            raise SecretResolutionError(
                f"Failed to access Secret Manager secret '{secret_id}' (version '{version}'): "
                f"{type(exc).__name__}"
            ) from exc

        decoded = response.payload.data.decode("utf-8").strip()
        if not decoded:
            raise SecretResolutionError(f"Secret Manager secret '{secret_id}' is empty.")
        logger.info(
            "Loaded secret from Secret Manager",
            extra={
                "event_type": "secret_loaded",
                "target_secret_id": secret_id,
                "target_secret_version": version,
                "source": "secret_manager",
            },
        )
        return SecretStr(decoded)

    def get_secret(
        self,
        *,
        secret_id: str,
        env_var: str | None = None,
        version: str = "latest",
        required: bool = False,
    ) -> SecretStr | None:
        """Resolve a secret without ever returning a hardcoded fallback value.

        Resolution order:
        - ``env``: reads ``env_var`` only.
        - ``secret_manager``: reads Google Cloud Secret Manager only.
        - ``auto``: prefers a non-empty ``env_var`` (for platform-injected
          Secret Manager bindings on Cloud Run / Agent Runtime), then queries
          Google Cloud Secret Manager when ``project_id`` is configured.
        """
        cache_key = f"{self.backend}:{secret_id}:{version}:{env_var or ''}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and cached.expires_at > now:
            return cached.value

        resolved: SecretStr | None = None

        if self.backend in ("env", "auto") and env_var:
            raw_env = os.getenv(env_var, "").strip()
            if raw_env:
                resolved = SecretStr(raw_env)

        if resolved is None and self.backend == "secret_manager":
            resolved = self._read_from_secret_manager(secret_id, version=version)
        elif (
            resolved is None
            and self.backend == "auto"
            and self.project_id
            and self.project_id != "your-gcp-project-id"
        ):
            try:
                resolved = self._read_from_secret_manager(secret_id, version=version)
            except SecretResolutionError:
                if required:
                    raise
                return None

        if resolved is None:
            if required:
                raise SecretResolutionError(
                    f"Required secret '{secret_id}' is not available "
                    f"(backend='{self.backend}', env_var='{env_var}')."
                )
            return None

        if self.cache_ttl_seconds > 0:
            self._cache[cache_key] = _CachedSecret(
                value=resolved,
                expires_at=now + self.cache_ttl_seconds,
            )
        return resolved

    def clear_cache(self) -> None:
        """Drop all cached secret values from memory."""
        self._cache.clear()
