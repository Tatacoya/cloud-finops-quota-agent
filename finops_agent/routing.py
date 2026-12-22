"""Strategic Flash vs. Pro model routing and resilient Gemini client builders."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from google.adk.models.google_llm import Gemini
from google.genai import types

from finops_agent.config import Settings

ModelTier = Literal["flash", "pro"]

_HIGH_COMPLEXITY_KEYWORDS: tuple[str, ...] = (
    "full audit",
    "executive",
    "root cause",
    "trade-off",
    "tradeoff",
    "committed use",
    "cud",
    "remediation plan",
    "across all projects",
    "compare",
    "adjust budget",
    "increase budget",
    "increase quota",
    "shut down",
    "shutdown",
)


@dataclass(frozen=True)
class ModelRoutingDecision:
    """Explainable routing choice between fast (Flash) and deep-reasoning (Pro) tiers."""

    tier: ModelTier
    model_id: str
    reason: str


def default_retry_options() -> types.HttpRetryOptions:
    """Exponential-backoff retry config for transient Vertex AI 429/5xx errors."""
    return types.HttpRetryOptions(
        attempts=4,
        initial_delay=1.0,
        max_delay=16.0,
        exp_base=2.0,
        jitter=0.5,
        http_status_codes=[429, 500, 502, 503, 504],
    )


def build_gemini_model(model_id: str) -> Gemini:
    """Construct an ADK ``Gemini`` wrapper with production retry options."""
    return Gemini(model=model_id, retry_options=default_retry_options())


def select_model_tier(
    query: str,
    settings: Settings,
    *,
    estimated_impact_usd: float = 0.0,
    environment: str | None = None,
    is_mutation: bool = False,
) -> ModelRoutingDecision:
    """Select Flash (low latency/cost) vs. Pro (deep reasoning/high stakes).

    Routing policy:
    - Route to **Pro** when executing mutations, touching high-dollar changes
      (>= $5,000), evaluating production multi-factor trade-offs, or matching
      complex synthesis keywords (audits, root-cause, CUD strategy).
    - Route to **Flash** for intent classification, single-project lookups,
      parallel telemetry collection, and event-history compaction.
    """
    if is_mutation:
        return ModelRoutingDecision(
            tier="pro",
            model_id=settings.reasoning_model,
            reason="Mutating workflow requires high-precision policy and argument reasoning.",
        )
    if estimated_impact_usd >= 5_000.0:
        return ModelRoutingDecision(
            tier="pro",
            model_id=settings.reasoning_model,
            reason=f"Estimated financial impact (${estimated_impact_usd:,.2f}) >= $5,000 threshold.",
        )
    lower = query.lower()
    matched = [kw for kw in _HIGH_COMPLEXITY_KEYWORDS if kw in lower]
    if matched:
        return ModelRoutingDecision(
            tier="pro",
            model_id=settings.reasoning_model,
            reason=f"Complex/high-stakes request matched: {', '.join(matched[:3])}.",
        )
    if environment == "prod" and len(query.split()) > 30:
        return ModelRoutingDecision(
            tier="pro",
            model_id=settings.reasoning_model,
            reason="Long multi-constraint production query routed to reasoning tier.",
        )
    return ModelRoutingDecision(
        tier="flash",
        model_id=settings.fast_model,
        reason="Standard lookup/triage routed to low-latency, cost-efficient Flash tier.",
    )
