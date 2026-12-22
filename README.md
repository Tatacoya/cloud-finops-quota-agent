# FinOps & Quota Guardian

> **Track:** Enterprise Agents · **Framework:** Google Agent Development Kit (ADK-Python 2.x)
> **Data Notice:** **100% synthetic / toy dataset.** All projects (`demo-*`), cost figures,
> quotas, anomalies, and contacts (`@example.com`, `555-01xx`) are fictional. Every
> mutating tool is simulated locally (`simulated: true`) and never touches real cloud
> billing accounts.

## Problem & Solution

- **Problem:** Cloud engineering and finance teams catch budget overruns, runaway
  query spikes, and regional quota exhaustion too late—usually by manually stitching
  together billing dashboards, quota tables, and idle-VM lists. Worse, naive
  automation either blindly raises budgets (masking waste), shuts down critical
  disaster-recovery standbys, or leaks personal data into logs and tickets.
- **Solution:** **FinOps & Quota Guardian** is a production-patterned, multi-agent
  enterprise assistant built with Google ADK-Python that automates read-only
  diagnosis in parallel, synthesizes and self-audits a prioritized remediation plan,
  and gates every high-impact change behind deterministic policy ceilings and
  explicit Human-in-the-Loop (HITL) approval.

Specifically, it helps engineering and finance teams:

1. Monitor month-to-date cloud spend, daily burn rate, month-end forecasts, and breached budget alerts.
2. Investigate SKU-level cost anomalies and separate **actionable** idle compute from **protected** disaster-recovery (DR) resources.
3. Track regional quota utilization, remaining headroom, and estimated days to exhaustion.
4. Synthesize and **self-audit** prioritized remediation plans before proposing any change.
5. Execute simulated remediations safely with **deterministic policy guardrails**, **explicit Human-in-the-Loop (HITL) approval stops**, **persistent sessions & async memory**, **active PII redaction**, **OpenTelemetry tracing**, and **Terraform + Secret Manager + CI/CD**.

---

## Architecture

```mermaid
flowchart TD
    U[User / Operator] --> IG[Input Security Guardrail<br/>Prompt-injection block + PII scrub]
    IG --> C[finops_coordinator<br/>LlmAgent · Flash tier<br/>preload_memory + read-only tools]

    C -->|Quick lookup / prefs| RT[Read-Only & Async Memory Tools<br/>Pydantic v2 JSON schemas + guided errors]
    C -->|Full / executive audit| SEQ
    C -->|State-changing request| EX[remediation_executor_agent<br/>LlmAgent · Pro tier]

    subgraph SEQ["full_audit_pipeline (SequentialAgent)"]
        PAR[parallel_telemetry_collectors<br/>ParallelAgent]
        PAR --> BA[budget_analyst_agent<br/>Flash · read-only]
        PAR --> QA[quota_analyst_agent<br/>Flash · read-only]
        BA --> LOOP[strategy_review_loop<br/>LoopAgent · max 2 passes]
        QA --> LOOP
        LOOP --> ST[optimization_strategist_agent<br/>Pro · root-cause & trade-offs]
        ST --> CR[governance_critic_agent<br/>Pro · self-eval + escalate]
    end

    EX --> PG[tool_policy_guardrail<br/>Change freeze · DR lock · hard caps]
    PG --> HITL{ADK require_confirmation<br/>Human-in-the-Loop}
    HITL -->|Approved / low-risk| AT[Simulated Mutating Tools<br/>alerts · quotas · budgets · stops · tickets]
    HITL -->|Paused| RES[ResumabilityConfig<br/>Checkpoint in Session DB]

    C --> OG[Output Safety Guardrail<br/>PII scrub + mutation-claim check]
    C -.->|after_agent_callback · non-blocking| MEM[(Async Memory<br/>SQLite / Vertex AI Memory Bank)]
    C -.->|App Plugins| OBS[FinOpsObservabilityPlugin<br/>JSON logs · Intent vs Outcome · OTel + Cloud Trace]
```

### Strategic Model Routing (Flash vs. Pro)

| Component | Tier | Default Model (Public Vertex AI ID) | Why |
| :--- | :---: | :--- | :--- |
| `finops_coordinator` | Flash | `gemini-3.8-flash` | Low-latency intent routing and single-project lookups |
| `budget_analyst_agent` / `quota_analyst_agent` | Flash | `gemini-3.8-flash` | Fast, parallel, read-only telemetry extraction |
| `LlmEventSummarizer` (compaction) | Flash | `gemini-3.8-flash` | Cost-efficient sliding-window & token-threshold compaction |
| `optimization_strategist_agent` | Pro | `gemini-3.1-pro-preview` | Multi-project root-cause and CUD/rightsizing trade-offs |
| `governance_critic_agent` | Pro | `gemini-3.1-pro-preview` | Rigorous self-evaluation of grounding, caps, and HITL flags |
| `remediation_executor_agent` | Pro | `gemini-3.1-pro-preview` | High-precision argument checks for HITL-gated mutations |

Both model IDs are configurable via `FINOPS_FAST_MODEL` and `FINOPS_REASONING_MODEL`,
and `finops_agent/routing.py` provides `select_model_tier()` plus exponential-backoff
`HttpRetryOptions` for transient `429`/`5xx` responses. Gemini 3 models use
`GOOGLE_CLOUD_LOCATION=global`.

---

## Governance, Guardrails & Human-in-the-Loop (HITL)

| Action / Tool | Separation of Duties | Hard Policy Ceiling (Blocked Pre-HITL) | HITL Confirmation (`require_confirmation`) |
| :--- | :--- | :--- | :--- |
| `apply_budget_cap_adjustment` | Executor only | `<= 2x` current budget and `<= $100,000`; blocked in prod change freeze | **Always** (`True`) |
| `submit_quota_increase_request` | Executor only | `<= 3x` current limit; blocked in prod change freeze | **Dynamic:** `prod`, any `GPU` metric, or `> 25%` increase |
| `schedule_idle_resource_shutdown` | Executor only | Blocks `protected=true` (e.g., DR standby); blocked in prod change freeze | **Dynamic:** `prod`, `staging`, or `> 1` resource |
| `create_budget_alert_rule` | Executor only | Never disables billing; threshold `10–200%`; alias channels only | **Dynamic:** `pager-oncall` or `prod` `< 50%` |
| `record_escalation_ticket` | Executor only | Active PII/secret redaction + `idempotency_key` dedup | Not required (non-destructive ticket) |

---

## Quickstart

### 1. Install (Python 3.11+ & `uv`)

```bash
git clone https://github.com/Tatacoya/cloud-finops-quota-agent.git
cd cloud-finops-quota-agent
uv sync --dev
```

### 2. Run Offline (Zero GCP Credentials Needed)

```bash
# Deterministic walkthrough of the 4 synthetic projects, anomalies, quotas, and HITL
make demo

# Lint, format check, unit tests, 10-case golden evaluation gate, and hygiene scan
make lint
make test
make eval
make hygiene

# Export explicit JSON Schema (Draft 2020-12) for every tool's input, output, and error
make schemas
```

### 3. Run Live Against Vertex AI

```bash
cp .env.example .env
# Edit .env and set GOOGLE_CLOUD_PROJECT (keep GOOGLE_CLOUD_LOCATION=global for Gemini 3)

gcloud auth login --update-adc
gcloud config set project YOUR_PROJECT_ID

# Option A: ADK interactive web playground
uv run adk web .

# Option B: CLI runner with persistent SQLite sessions, memory & interactive HITL prompts
uv run python -m finops_agent.runner --prompt "Run a full audit of our production projects."
uv run python -m finops_agent.runner --prompt "Increase CPUS quota in us-central1 for demo-checkout-prod to 650 for peak season."

# Option C: Live ADK AgentEvaluator against the golden dataset
uv run python eval/run_eval.py --mode live --num-runs 1
```

### 4. Deploy with Terraform & `agents-cli`

See **[docs/deployment.md](docs/deployment.md)** and **[terraform/README.md](terraform/README.md)** for the full step-by-step guide:

```bash
# 1. Provision APIs, least-privilege SA, Secret Manager containers, GCS staging, metrics
terraform -chdir=terraform init
terraform -chdir=terraform apply -var="project_id=YOUR_PROJECT_ID"

# 2. Populate secrets out-of-band (never committed to Git or Terraform state)
read -rs WEBHOOK_TOKEN
printf '%s' "${WEBHOOK_TOKEN}" | gcloud secrets versions add finops-alert-webhook-token --data-file=-
unset WEBHOOK_TOKEN

# 3. Deploy to Agent Runtime using google-agents-cli (reads agents-cli-manifest.yaml)
uv tool install google-agents-cli --upgrade
agents-cli playground   # optional local check
agents-cli deploy
```

---

## Synthetic Portfolio (`finops_agent/data/synthetic_store.py`)

| Project ID | Env | MTD Spend / Budget (Day 20/30) | Health | Notable Synthetic Signal |
| :--- | :---: | :---: | :---: | :--- |
| `demo-checkout-prod` | `prod` | `$36,800 / $40,000` (92%) | `critical` | Forecast `$55.2k`; `CPUS` 455/500 (91%); protected DR VM `vm-checkout-dr-standby-01` |
| `demo-analytics-prod` | `prod` | `$26,400 / $25,000` (105.6%) | `over_budget` | BigQuery `SELECT *` spike (`+$940/day`); `BIGQUERY_SLOTS` 470/500 (94%) |
| `demo-ml-staging` | `staging` | `$8,100 / $12,000` (67.5%) | `warning` | `NVIDIA_L4_GPUS` 19/20 (95%, ~2d left); 2 idle GPU VMs (`$2,700/mo`) |
| `demo-storefront-dev` | `dev` | `$1,950 / $5,000` (39%) | `healthy` | Healthy quotas; 2 idle dev VMs (`$320/mo`) |

---

## AgentOps Rubric Traceability (5 Pillars / 95 Points)

| Pillar | Capability | Where Implemented |
| :--- | :--- | :--- |
| **1. Tool & Interface Design** (20 pts) | Comprehensive docstrings, descriptive verb-noun names, strict Pydantic v2 JSON input/output schemas, guided recovery errors | `finops_agent/tools/`, `finops_agent/schemas.py`, `schemas/tools_schema.json`, `ReflectAndRetryToolPlugin` |
| **2. Context & Memory** (20 pts) | Versioned system-prompt constitution (`static_instruction`), ADK `EventsCompactionConfig` + `ContextCacheConfig` + payload truncation, persistent `DatabaseSessionService` / `VertexAiSessionService` & `SqliteMemoryService` / `VertexAiMemoryBankService`, non-blocking async memory sync | `finops_agent/prompts.py`, `finops_agent/agent.py`, `finops_agent/memory/services.py`, `finops_agent/tools/memory_tools.py` |
| **3. Orchestration & Logic** (20 pts) | Coordinator + `SequentialAgent` + `ParallelAgent` + `LoopAgent` critic + separated executor, Flash vs. Pro routing, input/tool/output guardrails & LLM self-eval, explicit HITL `require_confirmation` + `ResumabilityConfig` | `finops_agent/agent.py`, `finops_agent/routing.py`, `finops_agent/guardrails.py`, `finops_agent/runner.py` |
| **4. Observability & Tracing** (20 pts) | Cloud-Logging-compatible structured JSON logs, `IntentOutcomeRecord` intent-vs-outcome capture, OpenTelemetry distributed tracing (`CloudTraceSpanExporter` + W3C propagation), active PII/secret redaction across logs, spans, prompts, memory, and tickets | `finops_agent/observability/{logging,plugin,tracing,pii}.py` |
| **5. Infrastructure & CI/CD** (15 pts) | 10-case ADK `EvalSet` golden dataset + offline/live runner, GitHub Actions CI/CD (with keyless WIF), Terraform IaC + `agents-cli` manifest & docs, Google Cloud Secret Manager injection (`SecretStr`, zero hardcoded keys) | `eval/`, `.github/workflows/ci.yml`, `terraform/`, `agents-cli-manifest.yaml`, `docs/deployment.md`, `finops_agent/secrets.py`, `scripts/check_hygiene.py` |

---

## Repository Layout

```text
.
├── .github/workflows/ci.yml      # Lint, pytest, offline golden eval, hygiene, Terraform, WIF deploy
├── agents-cli-manifest.yaml      # google-agents-cli deployment manifest (agent_runtime)
├── Dockerfile                    # Non-root Python 3.13 container for optional Cloud Run v2
├── Makefile                      # Developer convenience targets
├── docs/deployment.md            # End-to-end Terraform, Secret Manager & agents-cli guide
├── eval/
│   ├── finops_golden.evalset.json
│   ├── test_config.json
│   └── run_eval.py               # Offline CI gate + live ADK AgentEvaluator
├── finops_agent/
│   ├── __init__.py               # Exports root_agent, app, build_app
│   ├── agent.py                  # Multi-agent hierarchy & App configuration
│   ├── config.py                 # Typed runtime Settings
│   ├── guardrails.py             # Input, tool-policy, and output self-check callbacks
│   ├── prompts.py                # Versioned System Constitution & specialist prompts
│   ├── routing.py                # Flash vs. Pro routing & retry policy
│   ├── runner.py                 # CLI runner with HITL pause/resume & offline demo
│   ├── schemas.py                # Strict Pydantic v2 input/output/error JSON schemas
│   ├── secrets.py                # Secret Manager provider (SecretStr, no fallbacks)
│   ├── data/synthetic_store.py   # 100% synthetic portfolio & payload compaction
│   ├── memory/services.py        # DatabaseSessionService, SqliteMemoryService, async sync
│   ├── observability/            # pii.py, logging.py, tracing.py, plugin.py
│   └── tools/                    # read_tools.py, action_tools.py, memory_tools.py
├── schemas/tools_schema.json     # Exported JSON Schemas for all tools
├── scripts/check_hygiene.py      # Secret & forbidden-artifact scanner
├── terraform/                    # versions.tf, variables.tf, main.tf, outputs.tf, README.md
└── tests/                        # Automated pytest suite
```

## License

Licensed under the [Apache License 2.0](LICENSE).
