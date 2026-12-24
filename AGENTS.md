# Repository Agent Instructions

## 1. Source of Truth & Scope Discipline
- Always read `SPEC.md` before planning or modifying code.
- Enforce `SPEC.md` Section 7 (Strict Scope Cuts). Never introduce user auth, OAuth flows, VPCs, NAT Gateways, RDS, EC2, or extra AWS services not specified in `SPEC.md`.
- Keep changes tightly scoped to the requested subsystem. Do not refactor unrelated modules or add dependencies without stating why they are necessary.

## 2. Toolchain & Standard Commands
Never use `pip`, manual virtualenvs, `npm`, or `yarn`.

- **Local Environment Baseline:** Ubuntu Linux (`x86_64`), `uv 0.13.x`, `pnpm 12.x`, `Node 26 LTS` (`v26.x`), `AWS CLI v2`, `Docker 29.x`.
- **Python (`worker/`, `evals/`):** Managed exclusively via `uv` with `.python-version` pinned to `3.12` (matching the AWS Lambda Python 3.12 AL2023 runtime) and a committed `uv.lock`.
  - Lint: `uv run ruff check .`
  - Format check: `uv run ruff format --check .`
  - Typecheck: `uv run mypy --strict worker evals`
  - Unit tests (offline): `uv run pytest`
- **TypeScript (`infra/`, `web/`):** Managed exclusively via `pnpm` (`12.x`) on `Node 26 LTS` (`>=24 <27` in `package.json` `engines` so Node 24 fallback remains valid) with strict `tsconfig.json`.
  - CDK unit/assertion tests: `pnpm --filter infra test`
  - CDK synth: `pnpm --filter infra synth`
  - Web typecheck & build: `pnpm --filter web build`
- **Unified Repo Targets:** Prefer `make check`, `make test`, and `make synth` once `Makefile` is created.

## 3. AWS & CDK Safety Rules
- **NEVER** execute `cdk deploy`, `cdk destroy`, or any mutating `aws` CLI command without explicit user approval in the current turn.
- Read-only validation (`cdk synth`, `cdk diff`, `pnpm --filter infra test`) is allowed.
- Apply least-privilege IAM grants (`table.grantReadWriteData`, `queue.grantSendMessages`, `bucket.grantPut`). Do not use wildcard `*` actions or resources unless strictly required by AWS and documented inline.
- Every CDK stack must include `aws-cdk-lib/assertions` unit tests verifying resource topology, SQS DLQ redrive settings, DynamoDB key schema, and IAM boundaries.
- Never hardcode AWS account IDs, secrets, webhook tokens, or API keys in source files.

## 4. Python & LLM Engineering Standards
- All Pydantic v2 models must set `ConfigDict(extra="forbid")` and live in `worker/schemas.py`.
- Keep prompt templates strictly under `prompts/v*/`—never inline prompt strings inside Lambda handlers.
- Emit structured JSON logs and CloudWatch Embedded Metric Format (EMF) metrics from `analysis_worker` for `latency_ms`, `input_tokens`, `output_tokens`, `estimated_cost_usd`, and `schema_retries`.
- Never trust raw LLM line citations; always run the deterministic unified-diff hunk validator before accepting a `TriageResult`.
- Keep unit tests 100% offline using mocks/fakes (`moto` or stub clients) so `make test` incurs zero AWS or LLM API charges.

## 5. Evaluation Harness Hygiene
- Never run live Promptfoo eval suites against paid APIs unless explicitly requested by the user.
- Preserve fixture schema integrity in `evals/fixtures/`—every fixture must contain both `diff.patch` and `expected.json`.
- When improving recall or false-positive rate, version a new prompt directory (`prompts/v2/`) rather than overwriting `prompts/v1/` so benchmark comparisons remain reproducible.

## 6. Verification Before Reporting Done
- Before finishing any implementation task, run the relevant checks (`make check`, `make test`, and `make synth` if `infra/` changed).
- Report exact pass/fail command output. Do not claim tests pass without running them.

## 7. Freshness & Live Verification
- Never hand-type or guess package versions from memory. Check live versions (`pnpm view <pkg> version`) or propose `pnpm add` / `uv add` commands (subject to user approval) instead.
- Before writing configuration or integration code for fast-moving tools (`Promptfoo`, `Vitest`, `pnpm 12`, GitHub Actions, or LLM SDKs/model IDs), use `search_web` and `read_url_content` to verify current official docs.
