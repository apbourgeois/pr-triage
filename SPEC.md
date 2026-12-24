# PR Defect-Triage Service & CI-Gated LLM Eval Harness

## 1. Objective
Build and deploy a serverless asynchronous GitHub PR defect-triage pipeline in AWS (TypeScript CDK v2 + Python 3.12) backed by a CI-gated Promptfoo evaluation harness and a read-only React/TypeScript operational console.

## 2. Monorepo Layout
- `infra/` — TypeScript AWS CDK v2 app (`pnpm` 12 workspace, Node 26 LTS), stack definitions, and CDK assertion tests (`Vitest`)
- `worker/` — Python 3.12 Lambda handlers, diff/hunk parser, Pydantic v2 schemas, LLM client, CloudWatch EMF telemetry (`uv` 0.13+, `Ruff`, `mypy --strict`, `pytest`)
- `prompts/` — Versioned prompt templates (e.g., `prompts/v1/system.txt`, `prompts/v1/user.txt`)
- `evals/` — 50-fixture golden diff dataset (`fixtures/`), deterministic Python scorers, and `promptfooconfig.yaml`
- `web/` — Read-only React + TypeScript operational and benchmark dashboard (`pnpm` 12 workspace)
- `.github/workflows/` — CI pipeline (lint, typecheck, unit tests, CDK assertions, cached Promptfoo eval gate, gated deploy)
- `Makefile` — Unified entrypoints (`make check`, `make test`, `make synth`)

## 3. AWS Architecture (CDK v2 Stacks)
All infrastructure must be reproducible via `cdk deploy` and cleanly removable via `cdk destroy` with zero manual AWS Console edits.

1. **DataStack**
   - **DynamoDB (`pr_triage_runs`):** `PAY_PER_REQUEST` billing storing PR triage runs and conditional idempotency locks; `GSI1` for chronological run queries and `GSI2` for direct `run_id` lookups.
   - **DynamoDB (`pr_triage_evals`):** `PAY_PER_REQUEST` billing storing eval benchmark runs; `GSI1` for chronological eval queries.
   - **S3 (`pr-triage-artifacts`):** Private bucket storing raw PR diffs, prompt/response traces, and eval benchmark reports; 30-day lifecycle expiration on raw traces.
2. **ComputeStack**
   - **API Gateway HTTP API:**
     - `POST /webhooks/github` -> `ingest_lambda`
     - `GET /api/runs`, `GET /api/runs/{run_id}`, `GET /api/evals` -> `read_api_lambda` (read-only for ops console)
   - **SQS Queue + DLQ:** Main queue visibility timeout at least 6x worker Lambda timeout (e.g., 360s visibility for 60s worker timeout). Redrive policy routes messages to DLQ after `maxReceiveCount: 3`.
   - **Python 3.12 Lambdas** (Amazon Linux 2023 runtime, Docker-bundled via `uv` export / shared Lambda layer, no VPC):
     - `ingest_lambda`: Verifies `X-Hub-Signature-256` HMAC using secret from AWS SSM Parameter Store (`SecureString`), validates PR event payload, enqueues job to SQS, returns `202 Accepted`.
     - `analysis_worker`: Consumes SQS batch (`batchSize: 1`, `reportBatchItemFailures: true`), acquires DynamoDB conditional idempotency lock, fetches/parses unified diff (using GitHub token from SSM Parameter Store), invokes LLM API (using API key from SSM Parameter Store), validates Pydantic output + hunk line bounds (max 1 bounded schema-repair retry), writes S3 trace + DynamoDB summary + CloudWatch EMF metrics.
     - `read_api_lambda`: Serves paginated run history, S3 trace links/payloads, DLQ depth, and eval summaries.
3. **WebStack**
   - Private S3 bucket + CloudFront distribution with Origin Access Control (OAC) hosting the static React/TS build.
4. **ObservabilityStack**
   - CloudWatch Alarms: DLQ visible messages > 0, `analysis_worker` error count > 0, p95 duration breach, and AWS Budget/Billing alert at 15 USD.

## 4. DynamoDB & S3 Schema

### DynamoDB Table 1: `pr_triage_runs`
| Entity | `PK` | `SK` | `GSI1PK` | `GSI1SK` | `GSI2PK` | `GSI2SK` | Key Attributes |
|---|---|---|---|---|---|---|---|
| **PR Run / Idempotency Lock** | `REPO#{owner}/{repo}#PR#{pr_number}` | `SHA#{commit_sha}#PROMPT#{prompt_version}` | `RUNS` | `{created_at_iso}#{run_id}` | `RUN#{run_id}` | `SHA#{commit_sha}#PROMPT#{prompt_version}` | `run_id`, `status` (`PROCESSING \| COMPLETED \| FAILED`), `attempt_count`, `lease_expires_at` (Unix epoch seconds, e.g. `now + 90s`), `verdict`, `finding_count`, `model_id`, `latency_ms`, `input_tokens`, `output_tokens`, `estimated_cost_usd`, `schema_retries`, `s3_trace_prefix` |

- **Idempotency & retry-safe lease rule:** `analysis_worker` acquires the run lock conditionally with `ConditionExpression: attribute_not_exists(PK) OR #status = :failed OR lease_expires_at < :now`, setting `status = PROCESSING`, updating `lease_expires_at` (e.g., `now + 90s`), and incrementing `attempt_count`. A `ConditionalCheckFailedException` exits cleanly as a no-op because the run is either already `COMPLETED` or holds an active, unexpired `PROCESSING` lease, while prior `FAILED` attempts or crashed/expired leases remain retryable via SQS.
- **`GSI1` (`ProjectionType.ALL`):** Supports chronological pagination for `GET /api/runs` on `GSI1PK = RUNS`.
- **`GSI2` (`ProjectionType.ALL`):** Enables `GET /api/runs/{run_id}` to query directly on `GSI2PK = RUN#{run_id}` without table scans.

### DynamoDB Table 2: `pr_triage_evals`
| Entity | `PK` | `SK` | `GSI1PK` | `GSI1SK` | Key Attributes |
|---|---|---|---|---|---|
| **Eval Benchmark Run** | `EVAL#{eval_run_id}` | `MODEL#{model_id}#PROMPT#{prompt_version}` | `EVALS` | `{created_at_iso}#{eval_run_id}#{model_id}#{prompt_version}` | `precision`, `recall`, `false_positive_rate`, `schema_pass_rate`, `phantom_line_rate`, `p95_latency_ms`, `cost_per_1k_prs_usd`, `s3_report_key` |

- **`GSI1` (`ProjectionType.ALL`):** Supports chronological listing for `GET /api/evals` on `GSI1PK = EVALS`.
- **IAM isolation:** `analysis_worker` only receives read/write access to `pr_triage_runs`; `read_api_lambda` receives read-only access to both `pr_triage_runs` and `pr_triage_evals`.

### SSM Parameter Store (`SecureString`, default `aws/ssm` KMS key)
- `/pr-triage/github-webhook-secret` — read by `ingest_lambda` for HMAC verification
- `/pr-triage/llm-api-key` — read by `analysis_worker` for LLM inference
- `/pr-triage/github-token` — read by `analysis_worker` for authenticated GitHub diff fetches (private repos and higher rate limits)

### S3 Key Layout
- `traces/{owner}/{repo}/{pr_number}/{commit_sha}/{prompt_version}/diff.patch`
- `traces/{owner}/{repo}/{pr_number}/{commit_sha}/{prompt_version}/request.json`
- `traces/{owner}/{repo}/{pr_number}/{commit_sha}/{prompt_version}/response.json`
- `evals/{eval_run_id}/summary.json`

## 5. Pydantic v2 Output Contract (`worker/schemas.py`)
All models use `ConfigDict(extra="forbid")`.

- **`DefectCategory` (Literal):** `sql_injection`, `auth_bypass`, `race_condition`, `n_plus_one`, `unhandled_async_error`, `iam_overprivileged`, `resource_leak`, `logic_bug`
- **`Severity` (Literal):** `critical`, `high`, `medium`, `low`
- **`DefectFinding`:**
  - `file_path: str` (relative repo path from diff header)
  - `line_number: int` (>= 1)
  - `category: DefectCategory`
  - `severity: Severity`
  - `confidence: float` (0.0 to 1.0)
  - `summary: str` (max 240 chars)
  - `suggested_fix: str` (max 500 chars)
- **`TriageResult`:**
  - `verdict: Literal["pass", "flag"]` (must be `"pass"` iff `findings` is empty)
  - `findings: list[DefectFinding]` (max 10 items)
  - `prompt_version: str`
  - `model_id: str`

### Deterministic Post-Validation Guardrails
1. Parse the unified diff into valid `(file_path, added_or_modified_line_ranges)`.
2. Reject or flag any `DefectFinding` citing a file or line outside changed hunks (phantom-line filter).
3. On Pydantic or hunk-validation failure, execute at most **1** repair retry passing the exact validation error back to the model; if retry fails, mark run `FAILED` and raise to trigger SQS retry/DLQ flow.

## 6. AI Evaluation Layer & CI Regression Gate (`evals/`)
- **Golden Dataset (50 fixtures total):**
  - **35 buggy diffs** across Python, TypeScript, and AWS CDK covering the `DefectCategory` enum. Each fixture includes `diff.patch` and `expected.json` (`is_clean: false`, expected `category`, `file_path`, and valid `line_range`).
  - **15 clean diffs** (`is_clean: true`, zero real defects) to measure false-positive rate.
- **Three-Tier Automated Scoring (Promptfoo + custom Python assertions):**
  1. *Deterministic (free):* Pydantic schema validity, hunk-line validity (zero phantom lines), latency ceiling, token/cost ceiling.
  2. *Ground-truth matching:* Precision, recall, and false-positive rate computed against `expected.json`.
  3. *LLM-as-a-judge (different model family than generator, 2-of-3 majority pass):* Technical accuracy and fix actionability on true-positive findings.
- **Hard CI Merge Gates (GitHub Actions on changes to `prompts/`, `worker/`, or `evals/`):**
  - Promptfoo disk cache enabled so unchanged fixtures do not re-bill API calls.
  - Block merge and `cdk deploy` if:
    - Schema pass rate < 100%
    - Phantom-line rate > 0%
    - Defect recall < 85%
    - Clean-diff false-positive rate > 15%
- **Required Matrix Experiment:** Compare at least 2 models (fast/cheap vs stronger reasoning) across at least 2 prompt versions (`v1` baseline vs `v2` hardened) and publish measured deltas in `README.md` and the Ops Console.

## 7. Strict Scope Cuts & Cost Ceiling
- **Budget:** Keep total AWS + LLM API spend under 15 USD. No NAT Gateways, no Lambda VPCs, no RDS, no EC2, no OpenSearch.
- **No Auth / SaaS Bloat:** No user login, no GitHub App OAuth/marketplace flow, no billing, no multi-tenant isolation. Single repo webhook secret + read-only demo dashboard.
- **No UI Rabbit Hole:** Cap React/TS console work at 3 days using a minimal table/chart library; no custom CSS polish.

## 8. Implementation Milestones
- **Phase 1 — Serverless Core:** Monorepo scaffold, CDK stacks + assertions, Python ingest/worker Lambdas, HMAC check, DynamoDB idempotency, S3 trace writes, live end-to-end test on a real GitHub PR.
- **Phase 2 — Evaluation Harness:** 50-fixture golden dataset, versioned prompts (`v1`, `v2`), Promptfoo + Python scorers, cached GitHub Actions regression gate, model/prompt matrix benchmark.
- **Phase 3 — Console & Verification:** Read-only React/TS Ops Console via CloudFront, 100-event synthetic load/replay test verifying SQS buffering/idempotency/DLQ, final `README.md` with ADRs and measured benchmark tables.
