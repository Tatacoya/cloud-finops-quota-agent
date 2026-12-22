"""Active, deterministic PII and credential redaction utilities.

Applied across structured JSON logs, OpenTelemetry span attributes/events,
LLM input/output guardrails, persistent memory writes, and escalation tickets.
Raw matched values are never logged or returned in redaction summaries.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

# Sensitive dictionary keys whose values are always masked regardless of format.
SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "id_token",
    "webhook_token",
    "auth_token",
    "authorization",
    "private_key",
    "client_secret",
    "cookie",
    "ssn",
    "social_security",
    "credit_card",
    "card_number",
    "cvv",
)

# Ordered regex rules: more specific patterns run before broader ones.
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_GCP_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")
_GENERIC_API_KEY_RE = re.compile(
    r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|webhook[_-]?token)"
    r"(\s*[:=]\s*[\"']?)([A-Za-z0-9\-_./+=]{12,})([\"']?)"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\w)"
)
_IPV4_RE = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
    r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
)
_DB_URL_PASSWORD_RE = re.compile(
    r"((?:postgres(?:ql)?|mysql|redis)(?:\+[a-z0-9]+)?://[^:\s/@]+:)([^@\s/]+)(@)"
)


@dataclass
class RedactionReport:
    """Counts of redacted items by category (never stores raw matched values)."""

    counts: dict[str, int] = field(default_factory=dict)

    def record(self, category: str, amount: int = 1) -> None:
        if amount > 0:
            self.counts[category] = self.counts.get(category, 0) + amount

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    @property
    def has_redactions(self) -> bool:
        return self.total > 0


def _passes_luhn(digits: str) -> bool:
    """Validate a candidate payment card digit sequence with the Luhn checksum."""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        num = int(ch)
        if idx % 2 == 1:
            num *= 2
            if num > 9:
                num -= 9
        total += num
    return total % 10 == 0


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    # Allow metadata fields that hold secret *names* or IDs rather than values.
    if lowered.endswith(("_secret_id", "_secret_name", "_secret_version", "_configured")):
        return False
    return any(fragment in lowered for fragment in SENSITIVE_KEY_FRAGMENTS)


def redact_text_with_report(text: str, *, redact_ips: bool = True) -> tuple[str, RedactionReport]:
    """Redact PII and credentials from a string and return category counts."""
    report = RedactionReport()
    if not text:
        return text, report

    def _sub(pattern: re.Pattern[str], replacement: str, category: str, value: str) -> str:
        updated, count = pattern.subn(replacement, value)
        report.record(category, count)
        return updated

    result = text
    result = _sub(_PEM_BLOCK_RE, "[REDACTED_PRIVATE_KEY]", "private_key", result)
    result = _sub(_DB_URL_PASSWORD_RE, r"\1[REDACTED_SECRET]\3", "db_password", result)
    result = _sub(_BEARER_RE, "Bearer [REDACTED_TOKEN]", "bearer_token", result)
    result = _sub(_JWT_RE, "[REDACTED_JWT]", "jwt", result)
    result = _sub(_GCP_KEY_RE, "[REDACTED_API_KEY]", "api_key", result)
    result = _sub(_GENERIC_API_KEY_RE, r"\1\2[REDACTED_SECRET]\4", "inline_secret", result)
    result = _sub(_EMAIL_RE, "[REDACTED_EMAIL]", "email", result)
    result = _sub(_SSN_RE, "[REDACTED_SSN]", "ssn", result)

    def _replace_card(match: re.Match[str]) -> str:
        raw = match.group(0)
        digits = re.sub(r"[ -]", "", raw)
        if _passes_luhn(digits):
            report.record("payment_card", 1)
            return "[REDACTED_CARD]"
        return raw

    result = _CARD_CANDIDATE_RE.sub(_replace_card, result)
    result = _sub(_PHONE_RE, "[REDACTED_PHONE]", "phone", result)

    if redact_ips:
        result = _sub(_IPV4_RE, "[REDACTED_IP]", "ipv4", result)

    return result, report


def redact_text(text: str, *, redact_ips: bool = True) -> str:
    """Return a PII- and secret-redacted copy of ``text``."""
    redacted, _ = redact_text_with_report(text, redact_ips=redact_ips)
    return redacted


def redact_value(
    value: Any,
    *,
    redact_ips: bool = True,
    _depth: int = 0,
    _max_depth: int = 12,
    report: RedactionReport | None = None,
) -> Any:
    """Recursively redact strings and sensitive keys in JSON-like structures."""
    if _depth > _max_depth:
        return "[REDACTED_MAX_DEPTH]"

    if isinstance(value, str):
        cleaned, sub_report = redact_text_with_report(value, redact_ips=redact_ips)
        if report is not None:
            for category, count in sub_report.counts.items():
                report.record(category, count)
        return cleaned

    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str) and v not in (None, "", False):
                sanitized[key_str] = "[REDACTED_SECRET]"
                if report is not None:
                    report.record("sensitive_key", 1)
            else:
                sanitized[key_str] = redact_value(
                    v,
                    redact_ips=redact_ips,
                    _depth=_depth + 1,
                    _max_depth=_max_depth,
                    report=report,
                )
        return sanitized

    if isinstance(value, list):
        return [
            redact_value(
                item,
                redact_ips=redact_ips,
                _depth=_depth + 1,
                _max_depth=_max_depth,
                report=report,
            )
            for item in value
        ]

    if isinstance(value, tuple):
        return tuple(
            redact_value(
                item,
                redact_ips=redact_ips,
                _depth=_depth + 1,
                _max_depth=_max_depth,
                report=report,
            )
            for item in value
        )

    return value
