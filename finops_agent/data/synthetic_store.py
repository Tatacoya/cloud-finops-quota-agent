"""100% synthetic FinOps & quota dataset (fictional organization, zero real data)."""

from __future__ import annotations

import copy
from typing import Any, TypeVar

T = TypeVar("T")

BILLING_DAY_OF_MONTH = 20
DAYS_IN_MONTH = 30

VALID_REGIONS: tuple[str, ...] = ("us-central1", "us-east1", "europe-west1", "global")

_INITIAL_PROJECTS: dict[str, dict[str, Any]] = {
    "demo-checkout-prod": {
        "project_id": "demo-checkout-prod",
        "display_name": "Example Retail — Checkout (Prod)",
        "environment": "prod",
        "cost_center": "CC-1001-COMMERCE",
        "owner_team": "checkout-platform",
        "monthly_budget_usd": 40_000.0,
        "mtd_spend_usd": 36_800.0,
        "alert_thresholds_pct": [50, 80, 90, 100],
        "top_services_usd": {
            "Compute Engine": 16_400.0,
            "Cloud SQL": 8_200.0,
            "BigQuery": 6_900.0,
            "Cloud Load Balancing": 3_100.0,
            "Cloud Logging": 2_200.0,
        },
        "anomalies": [
            {
                "anomaly_id": "ANOM-CHK-01",
                "service": "Compute Engine",
                "sku_category": "N2 On-Demand vCPU",
                "baseline_daily_usd": 520.0,
                "observed_daily_usd": 980.0,
                "severity": "high",
                "suspected_root_cause": (
                    "Autoscaler minimum replicas remained pinned at 48 after a synthetic "
                    "flash-sale load test; 0% covered by Committed Use Discounts (CUDs)."
                ),
                "recommended_action": (
                    "Restore baseline min_replicas to 16 after verifying traffic, and "
                    "evaluate a 1-year spend-based CUD for steady-state compute."
                ),
            },
            {
                "anomaly_id": "ANOM-CHK-02",
                "service": "Cloud Logging",
                "sku_category": "Log Data Ingestion",
                "baseline_daily_usd": 45.0,
                "observed_daily_usd": 140.0,
                "severity": "medium",
                "suspected_root_cause": "DEBUG-level request logging left enabled on checkout-api.",
                "recommended_action": "Reset log level to INFO and add an exclusion filter for health checks.",
            },
        ],
        "quotas": [
            {
                "region": "us-central1",
                "service": "compute.googleapis.com",
                "metric": "CPUS",
                "current_usage": 455,
                "current_limit": 500,
                "daily_growth_rate": 9.0,
            },
            {
                "region": "us-central1",
                "service": "compute.googleapis.com",
                "metric": "IN_USE_ADDRESSES",
                "current_usage": 42,
                "current_limit": 64,
                "daily_growth_rate": 0.5,
            },
            {
                "region": "us-east1",
                "service": "compute.googleapis.com",
                "metric": "CPUS",
                "current_usage": 210,
                "current_limit": 400,
                "daily_growth_rate": 2.0,
            },
        ],
        "idle_resources": [
            {
                "resource_id": "vm-checkout-loadgen-01",
                "resource_type": "gce_instance",
                "region": "us-central1",
                "avg_cpu_pct_14d": 1.2,
                "idle_days": 11,
                "estimated_monthly_savings_usd": 640.0,
                "protected": False,
                "protection_reason": None,
            },
            {
                "resource_id": "vm-checkout-dr-standby-01",
                "resource_type": "gce_instance",
                "region": "us-east1",
                "avg_cpu_pct_14d": 2.0,
                "idle_days": 30,
                "estimated_monthly_savings_usd": 1_120.0,
                "protected": True,
                "protection_reason": "Active disaster-recovery warm standby tagged dr-critical=true.",
            },
        ],
    },
    "demo-analytics-prod": {
        "project_id": "demo-analytics-prod",
        "display_name": "Example Retail — Data & Analytics (Prod)",
        "environment": "prod",
        "cost_center": "CC-2040-DATA",
        "owner_team": "data-platform",
        "monthly_budget_usd": 25_000.0,
        "mtd_spend_usd": 26_400.0,
        "alert_thresholds_pct": [50, 80, 100],
        "top_services_usd": {
            "BigQuery": 18_900.0,
            "Dataflow": 4_100.0,
            "Cloud Storage": 2_600.0,
            "Pub/Sub": 800.0,
        },
        "anomalies": [
            {
                "anomaly_id": "ANOM-ANA-01",
                "service": "BigQuery",
                "sku_category": "On-Demand Analysis (TiB scanned)",
                "baseline_daily_usd": 420.0,
                "observed_daily_usd": 1_360.0,
                "severity": "critical",
                "suspected_root_cause": (
                    "Hourly BI dashboard query runs SELECT * on an unpartitioned 140 TB "
                    "events table without a date filter."
                ),
                "recommended_action": (
                    "Require partition filters on events_raw, project only needed columns, "
                    "and set per-query maximum_bytes_billed caps."
                ),
            },
        ],
        "quotas": [
            {
                "region": "us-central1",
                "service": "bigquery.googleapis.com",
                "metric": "BIGQUERY_SLOTS",
                "current_usage": 470,
                "current_limit": 500,
                "daily_growth_rate": 10.0,
            },
            {
                "region": "us-central1",
                "service": "compute.googleapis.com",
                "metric": "DISKS_TOTAL_GB",
                "current_usage": 8_200,
                "current_limit": 10_000,
                "daily_growth_rate": 120.0,
            },
        ],
        "idle_resources": [
            {
                "resource_id": "vm-analytics-notebook-04",
                "resource_type": "gce_instance",
                "region": "us-central1",
                "avg_cpu_pct_14d": 0.4,
                "idle_days": 19,
                "estimated_monthly_savings_usd": 490.0,
                "protected": False,
                "protection_reason": None,
            },
        ],
    },
    "demo-ml-staging": {
        "project_id": "demo-ml-staging",
        "display_name": "Example Retail — ML Experiments (Staging)",
        "environment": "staging",
        "cost_center": "CC-3090-AI",
        "owner_team": "applied-ml",
        "monthly_budget_usd": 12_000.0,
        "mtd_spend_usd": 8_100.0,
        "alert_thresholds_pct": [75, 100],
        "top_services_usd": {
            "Compute Engine (GPU)": 5_200.0,
            "Vertex AI": 2_100.0,
            "Cloud Storage": 800.0,
        },
        "anomalies": [
            {
                "anomaly_id": "ANOM-ML-01",
                "service": "Compute Engine (GPU)",
                "sku_category": "NVIDIA L4 GPU Attached",
                "baseline_daily_usd": 180.0,
                "observed_daily_usd": 310.0,
                "severity": "medium",
                "suspected_root_cause": "Two evaluation GPU VMs remained running after batch jobs exited.",
                "recommended_action": "Schedule overnight shutdown and move batch experiments to Spot VMs.",
            },
        ],
        "quotas": [
            {
                "region": "us-central1",
                "service": "compute.googleapis.com",
                "metric": "NVIDIA_L4_GPUS",
                "current_usage": 19,
                "current_limit": 20,
                "daily_growth_rate": 0.5,
            },
            {
                "region": "global",
                "service": "aiplatform.googleapis.com",
                "metric": "ONLINE_PREDICTION_RPM",
                "current_usage": 380,
                "current_limit": 600,
                "daily_growth_rate": 8.0,
            },
        ],
        "idle_resources": [
            {
                "resource_id": "vm-ml-eval-gpu-01",
                "resource_type": "gce_gpu_instance",
                "region": "us-central1",
                "avg_cpu_pct_14d": 0.8,
                "idle_days": 9,
                "estimated_monthly_savings_usd": 1_350.0,
                "protected": False,
                "protection_reason": None,
            },
            {
                "resource_id": "vm-ml-eval-gpu-02",
                "resource_type": "gce_gpu_instance",
                "region": "us-central1",
                "avg_cpu_pct_14d": 0.5,
                "idle_days": 7,
                "estimated_monthly_savings_usd": 1_350.0,
                "protected": False,
                "protection_reason": None,
            },
        ],
    },
    "demo-storefront-dev": {
        "project_id": "demo-storefront-dev",
        "display_name": "Example Retail — Storefront (Dev)",
        "environment": "dev",
        "cost_center": "CC-1001-COMMERCE",
        "owner_team": "storefront-web",
        "monthly_budget_usd": 5_000.0,
        "mtd_spend_usd": 1_950.0,
        "alert_thresholds_pct": [80, 100],
        "top_services_usd": {
            "Cloud Run": 850.0,
            "Compute Engine": 700.0,
            "Cloud Storage": 400.0,
        },
        "anomalies": [],
        "quotas": [
            {
                "region": "us-central1",
                "service": "compute.googleapis.com",
                "metric": "CPUS",
                "current_usage": 32,
                "current_limit": 100,
                "daily_growth_rate": 0.5,
            },
            {
                "region": "europe-west1",
                "service": "compute.googleapis.com",
                "metric": "CPUS",
                "current_usage": 16,
                "current_limit": 64,
                "daily_growth_rate": 0.0,
            },
        ],
        "idle_resources": [
            {
                "resource_id": "vm-dev-sandbox-07",
                "resource_type": "gce_instance",
                "region": "us-central1",
                "avg_cpu_pct_14d": 0.3,
                "idle_days": 15,
                "estimated_monthly_savings_usd": 180.0,
                "protected": False,
                "protection_reason": None,
            },
            {
                "resource_id": "vm-dev-sandbox-09",
                "resource_type": "gce_instance",
                "region": "europe-west1",
                "avg_cpu_pct_14d": 0.6,
                "idle_days": 12,
                "estimated_monthly_savings_usd": 140.0,
                "protected": False,
                "protection_reason": None,
            },
        ],
    },
}


def compact_items(items: list[T], max_items: int) -> tuple[list[T], bool]:
    """Cap list payloads returned to the LLM to prevent context-window bloat."""
    if len(items) <= max_items:
        return items, False
    return items[:max_items], True


class SyntheticFinOpsStore:
    """Mutable, resettable synthetic backend simulating cloud billing and quota APIs."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """Restore initial synthetic fixtures (used by tests and offline evals)."""
        self.projects: dict[str, dict[str, Any]] = copy.deepcopy(_INITIAL_PROJECTS)
        self.alert_rules: dict[str, dict[str, Any]] = {}
        self.quota_requests: list[dict[str, Any]] = []
        self.budget_changes: list[dict[str, Any]] = []
        self.shutdown_schedules: list[dict[str, Any]] = []
        self.tickets: dict[str, dict[str, Any]] = {}
        self.ticket_idempotency: dict[str, str] = {}
        self._counter = 1000

    def next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"

    def project_ids(self) -> list[str]:
        return sorted(self.projects.keys())

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        return self.projects.get(project_id)

    def find_quota(self, project_id: str, region: str, metric: str) -> dict[str, Any] | None:
        project = self.get_project(project_id)
        if not project:
            return None
        for quota in project["quotas"]:
            if quota["region"] == region and quota["metric"].upper() == metric.upper():
                return quota
        return None


STORE = SyntheticFinOpsStore()
