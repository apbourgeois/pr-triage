"""SQS PR defect analysis worker Lambda handler."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import boto3
import httpx
from botocore.exceptions import ClientError
from pydantic import ValidationError

from worker.diff_parser import (
    ParsedDiff,
    format_phantom_line_errors,
    parse_unified_diff,
    validate_findings_against_diff,
)
from worker.llm import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MODEL_ID,
    DEFAULT_THINKING_LEVEL,
    GeminiRestClient,
    LlmClient,
    LlmMessage,
    LlmResponse,
)
from worker.schemas import LlmTriageOutput, TriageJobMessage, TriageResult
from worker.telemetry import emit_worker_emf, log_json

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_ssm import SSMClient

LEASE_SECONDS = 90
MAX_REPAIR_RETRIES = 1
GITHUB_API_BASE_URL = "https://api.github.com"
GITHUB_HTTP_TIMEOUT = httpx.Timeout(10.0)
PROMPTS_ROOT = Path(__file__).resolve().parent.parent / "prompts"

_SSM_SECRET_CACHE: dict[str, str] = {}
_DYNAMODB_CLIENT: DynamoDBClient | None = None
_S3_CLIENT: S3Client | None = None
_SSM_CLIENT: SSMClient | None = None


class _ValidationExhaustedError(RuntimeError):
    """Raised when schema or phantom-line validation fails even after repair retry."""


@dataclass(frozen=True)
class _RunLock:
    pk: str
    sk: str
    run_id: str
    created_at: str
    attempt_count: int
    s3_trace_prefix: str


@dataclass
class _AttemptRecord:
    attempt: int
    raw_text: str
    finish_reason: str | None
    input_tokens: int
    output_tokens: int
    thoughts_tokens: int
    estimated_cost_usd: float
    latency_ms: int
    validation_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "raw_text": self.raw_text,
            "finish_reason": self.finish_reason,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "thoughts_tokens": self.thoughts_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "latency_ms": self.latency_ms,
            "validation_error": self.validation_error,
        }


def clear_caches() -> None:
    """Reset cold-start SSM and boto3 caches (intended for unit tests)."""
    global _DYNAMODB_CLIENT, _S3_CLIENT, _SSM_CLIENT
    _SSM_SECRET_CACHE.clear()
    _DYNAMODB_CLIENT = None
    _S3_CLIENT = None
    _SSM_CLIENT = None


def _get_dynamodb_client() -> DynamoDBClient:
    global _DYNAMODB_CLIENT
    if _DYNAMODB_CLIENT is None:
        _DYNAMODB_CLIENT = boto3.client("dynamodb")
    return _DYNAMODB_CLIENT


def _get_s3_client() -> S3Client:
    global _S3_CLIENT
    if _S3_CLIENT is None:
        _S3_CLIENT = boto3.client("s3")
    return _S3_CLIENT


def _get_ssm_client() -> SSMClient:
    global _SSM_CLIENT
    if _SSM_CLIENT is None:
        _SSM_CLIENT = boto3.client("ssm")
    return _SSM_CLIENT


def _get_ssm_secret(param_name: str, *, ssm_client: SSMClient | None = None) -> str:
    if ssm_client is None and param_name in _SSM_SECRET_CACHE:
        return _SSM_SECRET_CACHE[param_name]

    client = ssm_client or _get_ssm_client()
    response = client.get_parameter(Name=param_name, WithDecryption=True)
    value = response["Parameter"].get("Value")
    if not value:
        raise RuntimeError(f"SSM parameter '{param_name}' is empty")

    if ssm_client is None:
        _SSM_SECRET_CACHE[param_name] = value
    return value


def _iso_from_epoch(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).isoformat().replace("+00:00", "Z")


def load_prompt_templates(
    prompt_version: str,
    *,
    prompts_root: Path = PROMPTS_ROOT,
) -> tuple[str, str]:
    """Load system.txt and user.txt from prompts/<prompt_version>/."""
    if (
        not prompt_version
        or "/" in prompt_version
        or "\\" in prompt_version
        or ".." in prompt_version
    ):
        raise ValueError(f"Invalid prompt_version: '{prompt_version}'")
    version_dir = prompts_root / prompt_version
    system_path = version_dir / "system.txt"
    user_path = version_dir / "user.txt"
    if not system_path.is_file() or not user_path.is_file():
        raise FileNotFoundError(
            f"Prompt templates not found for version '{prompt_version}' under {version_dir}"
        )
    return system_path.read_text(encoding="utf-8"), user_path.read_text(encoding="utf-8")


def render_user_prompt(
    template: str,
    *,
    job: TriageJobMessage,
    parsed_diff: ParsedDiff,
) -> str:
    """Substitute template placeholders without invoking str.format on raw code diffs."""
    truncation_notice = ""
    if parsed_diff.truncated:
        truncation_notice = (
            f"Note: Diff was truncated to {parsed_diff.included_lines} lines / "
            f"{parsed_diff.included_bytes} bytes from {parsed_diff.original_lines} lines / "
            f"{parsed_diff.original_bytes} bytes. Review only the included hunks below.\n"
        )

    replacements = {
        "{{OWNER}}": job.owner,
        "{{REPO}}": job.repo,
        "{{PR_NUMBER}}": str(job.pr_number),
        "{{BASE_SHA}}": job.base_sha,
        "{{COMMIT_SHA}}": job.commit_sha,
        "{{TRUNCATION_NOTICE}}": truncation_notice,
        "{{VALID_HUNKS}}": parsed_diff.format_valid_hunks_summary(),
        "{{DIFF}}": parsed_diff.filtered_diff,
    }
    rendered = template
    for token, value in replacements.items():
        rendered = rendered.replace(token, value)
    return rendered


def _acquire_run_lock(
    *,
    dynamodb_client: DynamoDBClient,
    table_name: str,
    job: TriageJobMessage,
    prompt_version: str,
    model_id: str,
    now_epoch: float,
) -> _RunLock | None:
    pk = f"REPO#{job.owner}/{job.repo}#PR#{job.pr_number}"
    sk = f"SHA#{job.commit_sha}#PROMPT#{prompt_version}"
    s3_trace_prefix = (
        f"traces/{job.owner}/{job.repo}/{job.pr_number}/{job.commit_sha}/{prompt_version}"
    )
    now_int = int(now_epoch)
    now_iso = _iso_from_epoch(now_epoch)
    lease_expires_at = now_int + LEASE_SECONDS
    gsi1sk = f"{now_iso}#{job.run_id}"
    gsi2pk = f"RUN#{job.run_id}"

    try:
        response = dynamodb_client.update_item(
            TableName=table_name,
            Key={"PK": {"S": pk}, "SK": {"S": sk}},
            ConditionExpression=(
                "attribute_not_exists(PK) OR #status = :failed "
                "OR (#status = :processing AND lease_expires_at < :now)"
            ),
            UpdateExpression=(
                "SET #status = :processing, "
                "lease_expires_at = :lease_expires_at, "
                "attempt_count = if_not_exists(attempt_count, :zero) + :one, "
                "run_id = if_not_exists(run_id, :run_id), "
                "created_at = if_not_exists(created_at, :now_iso), "
                "updated_at = :now_iso, "
                "#owner = :owner, "
                "repo = :repo, "
                "pr_number = :pr_number, "
                "base_sha = :base_sha, "
                "commit_sha = :commit_sha, "
                "prompt_version = :prompt_version, "
                "model_id = :model_id, "
                "s3_trace_prefix = :s3_trace_prefix, "
                "GSI1PK = :gsi1pk, "
                "GSI1SK = if_not_exists(GSI1SK, :gsi1sk), "
                "GSI2PK = if_not_exists(GSI2PK, :gsi2pk), "
                "GSI2SK = :gsi2sk"
            ),
            ExpressionAttributeNames={"#status": "status", "#owner": "owner"},
            ExpressionAttributeValues={
                ":processing": {"S": "PROCESSING"},
                ":failed": {"S": "FAILED"},
                ":now": {"N": str(now_int)},
                ":lease_expires_at": {"N": str(lease_expires_at)},
                ":zero": {"N": "0"},
                ":one": {"N": "1"},
                ":run_id": {"S": job.run_id},
                ":now_iso": {"S": now_iso},
                ":owner": {"S": job.owner},
                ":repo": {"S": job.repo},
                ":pr_number": {"N": str(job.pr_number)},
                ":base_sha": {"S": job.base_sha},
                ":commit_sha": {"S": job.commit_sha},
                ":prompt_version": {"S": prompt_version},
                ":model_id": {"S": model_id},
                ":s3_trace_prefix": {"S": s3_trace_prefix},
                ":gsi1pk": {"S": "RUNS"},
                ":gsi1sk": {"S": gsi1sk},
                ":gsi2pk": {"S": gsi2pk},
                ":gsi2sk": {"S": sk},
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return None
        raise

    attrs = response.get("Attributes", {})
    authoritative_run_id = attrs.get("run_id", {}).get("S", job.run_id)
    authoritative_created_at = attrs.get("created_at", {}).get("S", now_iso)
    attempt_count = int(attrs.get("attempt_count", {}).get("N", "1"))
    return _RunLock(
        pk=pk,
        sk=sk,
        run_id=authoritative_run_id,
        created_at=authoritative_created_at,
        attempt_count=attempt_count,
        s3_trace_prefix=s3_trace_prefix,
    )


def _mark_run_completed(
    *,
    dynamodb_client: DynamoDBClient,
    table_name: str,
    lock: _RunLock,
    result: TriageResult,
    latency_ms: int,
    input_tokens: int,
    output_tokens: int,
    estimated_cost_usd: float,
    schema_retries: int,
    now_epoch: float,
) -> None:
    now_iso = _iso_from_epoch(now_epoch)
    dynamodb_client.update_item(
        TableName=table_name,
        Key={"PK": {"S": lock.pk}, "SK": {"S": lock.sk}},
        UpdateExpression=(
            "SET #status = :completed, "
            "verdict = :verdict, "
            "finding_count = :finding_count, "
            "model_id = :model_id, "
            "latency_ms = :latency_ms, "
            "input_tokens = :input_tokens, "
            "output_tokens = :output_tokens, "
            "estimated_cost_usd = :estimated_cost_usd, "
            "schema_retries = :schema_retries, "
            "s3_trace_prefix = :s3_trace_prefix, "
            "GSI1PK = :gsi1pk, "
            "GSI1SK = :gsi1sk, "
            "GSI2PK = :gsi2pk, "
            "GSI2SK = :gsi2sk, "
            "updated_at = :now_iso, "
            "completed_at = :now_iso "
            "REMOVE lease_expires_at, last_error"
        ),
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":completed": {"S": "COMPLETED"},
            ":verdict": {"S": result.verdict},
            ":finding_count": {"N": str(len(result.findings))},
            ":model_id": {"S": result.model_id},
            ":latency_ms": {"N": str(latency_ms)},
            ":input_tokens": {"N": str(input_tokens)},
            ":output_tokens": {"N": str(output_tokens)},
            ":estimated_cost_usd": {"N": f"{estimated_cost_usd:.6f}"},
            ":schema_retries": {"N": str(schema_retries)},
            ":s3_trace_prefix": {"S": lock.s3_trace_prefix},
            ":gsi1pk": {"S": "RUNS"},
            ":gsi1sk": {"S": f"{lock.created_at}#{lock.run_id}"},
            ":gsi2pk": {"S": f"RUN#{lock.run_id}"},
            ":gsi2sk": {"S": lock.sk},
            ":now_iso": {"S": now_iso},
        },
    )


def _mark_run_failed(
    *,
    dynamodb_client: DynamoDBClient,
    table_name: str,
    lock: _RunLock,
    error_message: str,
    latency_ms: int,
    input_tokens: int,
    output_tokens: int,
    estimated_cost_usd: float,
    schema_retries: int,
    now_epoch: float,
) -> None:
    now_iso = _iso_from_epoch(now_epoch)
    dynamodb_client.update_item(
        TableName=table_name,
        Key={"PK": {"S": lock.pk}, "SK": {"S": lock.sk}},
        UpdateExpression=(
            "SET #status = :failed, "
            "last_error = :last_error, "
            "latency_ms = :latency_ms, "
            "input_tokens = :input_tokens, "
            "output_tokens = :output_tokens, "
            "estimated_cost_usd = :estimated_cost_usd, "
            "schema_retries = :schema_retries, "
            "s3_trace_prefix = :s3_trace_prefix, "
            "updated_at = :now_iso "
            "REMOVE lease_expires_at"
        ),
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":failed": {"S": "FAILED"},
            ":last_error": {"S": error_message[:1000]},
            ":latency_ms": {"N": str(latency_ms)},
            ":input_tokens": {"N": str(input_tokens)},
            ":output_tokens": {"N": str(output_tokens)},
            ":estimated_cost_usd": {"N": f"{estimated_cost_usd:.6f}"},
            ":schema_retries": {"N": str(schema_retries)},
            ":s3_trace_prefix": {"S": lock.s3_trace_prefix},
            ":now_iso": {"S": now_iso},
        },
    )


def _fetch_github_diff(
    job: TriageJobMessage,
    *,
    github_token: str,
    http_client: httpx.Client | None = None,
    github_api_base_url: str = GITHUB_API_BASE_URL,
) -> str:
    url = (
        f"{github_api_base_url.rstrip('/')}/repos/{job.owner}/{job.repo}"
        f"/compare/{job.base_sha}...{job.commit_sha}"
    )
    headers = {
        "Accept": "application/vnd.github.diff",
        "Authorization": f"Bearer {github_token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "pr-triage-worker",
    }
    try:
        if http_client is not None:
            response = http_client.get(url, headers=headers, timeout=GITHUB_HTTP_TIMEOUT)
        else:
            with httpx.Client(timeout=GITHUB_HTTP_TIMEOUT) as client:
                response = client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"GitHub compare diff request failed for {job.owner}/{job.repo}#{job.pr_number}: {exc}"
        ) from exc

    if response.status_code >= 400:
        raise RuntimeError(
            f"GitHub compare diff returned HTTP {response.status_code} for "
            f"{job.owner}/{job.repo}#{job.pr_number}: {response.text[:300]}"
        )
    return response.text


def _write_s3_traces(
    *,
    s3_client: S3Client,
    bucket: str,
    prefix: str,
    raw_diff: str,
    request_trace: dict[str, Any],
    response_trace: dict[str, Any],
) -> None:
    s3_client.put_object(
        Bucket=bucket,
        Key=f"{prefix}/diff.patch",
        Body=raw_diff.encode("utf-8"),
        ContentType="text/plain; charset=utf-8",
    )
    s3_client.put_object(
        Bucket=bucket,
        Key=f"{prefix}/request.json",
        Body=json.dumps(request_trace, indent=2, default=str).encode("utf-8"),
        ContentType="application/json",
    )
    s3_client.put_object(
        Bucket=bucket,
        Key=f"{prefix}/response.json",
        Body=json.dumps(response_trace, indent=2, default=str).encode("utf-8"),
        ContentType="application/json",
    )


def _validate_llm_output(
    raw_text: str,
    *,
    parsed_diff: ParsedDiff,
    prompt_version: str,
    model_id: str,
) -> tuple[TriageResult | None, str | None]:
    try:
        llm_output = LlmTriageOutput.model_validate_json(raw_text)
    except ValidationError as exc:
        return None, f"Schema validation failed:\n{exc}"

    phantom_errors = validate_findings_against_diff(llm_output.findings, parsed_diff)
    if phantom_errors:
        return None, format_phantom_line_errors(phantom_errors, parsed_diff)

    result = TriageResult.from_llm_output(
        llm_output,
        prompt_version=prompt_version,
        model_id=model_id,
    )
    return result, None


def _build_default_llm_client(
    *,
    ssm_client: SSMClient | None,
    model_id: str,
    thinking_level: str,
    max_output_tokens: int,
) -> LlmClient:
    api_key = _get_ssm_secret(os.environ["LLM_API_KEY_PARAM"], ssm_client=ssm_client)
    return GeminiRestClient(
        api_key=api_key,
        model_id=model_id,
        thinking_level=thinking_level,
        max_output_tokens=max_output_tokens,
    )


def _process_single_job(
    job: TriageJobMessage,
    *,
    dynamodb_client: DynamoDBClient,
    s3_client: S3Client,
    ssm_client: SSMClient | None,
    llm_client: LlmClient | None,
    github_http_client: httpx.Client | None,
    prompts_root: Path,
    now_fn: Callable[[], float],
) -> None:
    table_name = os.environ["RUNS_TABLE_NAME"]
    artifacts_bucket = os.environ["ARTIFACTS_BUCKET"]
    prompt_version = os.environ.get("PROMPT_VERSION", "v1")
    configured_model_id = os.environ.get("MODEL_ID", DEFAULT_MODEL_ID)
    configured_thinking_level = os.environ.get("THINKING_LEVEL", DEFAULT_THINKING_LEVEL)
    configured_max_output_tokens = int(
        os.environ.get("MAX_OUTPUT_TOKENS", str(DEFAULT_MAX_OUTPUT_TOKENS))
    )

    effective_model_id = llm_client.model_id if llm_client is not None else configured_model_id
    effective_thinking_level = (
        llm_client.thinking_level if llm_client is not None else configured_thinking_level
    )
    effective_max_output_tokens = (
        llm_client.max_output_tokens if llm_client is not None else configured_max_output_tokens
    )

    lock = _acquire_run_lock(
        dynamodb_client=dynamodb_client,
        table_name=table_name,
        job=job,
        prompt_version=prompt_version,
        model_id=effective_model_id,
        now_epoch=now_fn(),
    )
    if lock is None:
        log_json(
            "INFO",
            "worker_lock_skipped",
            run_id=job.run_id,
            owner=job.owner,
            repo=job.repo,
            pr_number=job.pr_number,
            commit_sha=job.commit_sha,
            prompt_version=prompt_version,
        )
        return

    started = time.perf_counter()
    total_input_tokens = 0
    total_output_tokens = 0
    total_cost_usd = 0.0
    schema_retries = 0
    raw_diff = ""
    attempts: list[_AttemptRecord] = []
    request_trace: dict[str, Any] = {
        "run_id": lock.run_id,
        "attempt_count": lock.attempt_count,
        "owner": job.owner,
        "repo": job.repo,
        "pr_number": job.pr_number,
        "base_sha": job.base_sha,
        "commit_sha": job.commit_sha,
        "prompt_version": prompt_version,
        "model_id": effective_model_id,
        "thinking_level": effective_thinking_level,
        "max_output_tokens": effective_max_output_tokens,
    }

    try:
        github_token = _get_ssm_secret(os.environ["GITHUB_TOKEN_PARAM"], ssm_client=ssm_client)
        raw_diff = _fetch_github_diff(
            job,
            github_token=github_token,
            http_client=github_http_client,
        )
        parsed_diff = parse_unified_diff(raw_diff)
        system_prompt, user_template = load_prompt_templates(
            prompt_version,
            prompts_root=prompts_root,
        )
        user_prompt = render_user_prompt(user_template, job=job, parsed_diff=parsed_diff)
        response_schema = LlmTriageOutput.model_json_schema()

        request_trace.update(
            {
                "system_prompt": system_prompt,
                "user_prompt": user_prompt,
                "diff_metadata": parsed_diff.to_metadata_dict(),
                "response_schema": response_schema,
            }
        )

        if not parsed_diff.has_analyzable_changes:
            result = TriageResult(
                verdict="pass",
                findings=[],
                prompt_version=prompt_version,
                model_id=effective_model_id,
            )
            short_circuit_reason = "no_analyzable_changes"
        else:
            short_circuit_reason = None
            client = llm_client or _build_default_llm_client(
                ssm_client=ssm_client,
                model_id=configured_model_id,
                thinking_level=configured_thinking_level,
                max_output_tokens=configured_max_output_tokens,
            )

            repair_turns: list[LlmMessage] = []
            validated_result: TriageResult | None = None
            last_validation_error: str | None = None

            for attempt_idx in range(MAX_REPAIR_RETRIES + 1):
                llm_resp: LlmResponse = client.generate(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    response_schema=response_schema,
                    repair_turns=repair_turns,
                )
                total_input_tokens += llm_resp.input_tokens
                total_output_tokens += llm_resp.output_tokens
                total_cost_usd = round(total_cost_usd + llm_resp.estimated_cost_usd, 6)

                validated_result, validation_error = _validate_llm_output(
                    llm_resp.raw_text,
                    parsed_diff=parsed_diff,
                    prompt_version=prompt_version,
                    model_id=client.model_id,
                )
                attempts.append(
                    _AttemptRecord(
                        attempt=attempt_idx + 1,
                        raw_text=llm_resp.raw_text,
                        finish_reason=llm_resp.finish_reason,
                        input_tokens=llm_resp.input_tokens,
                        output_tokens=llm_resp.output_tokens,
                        thoughts_tokens=llm_resp.thoughts_tokens,
                        estimated_cost_usd=llm_resp.estimated_cost_usd,
                        latency_ms=llm_resp.latency_ms,
                        validation_error=validation_error,
                    )
                )

                if validated_result is not None:
                    break

                last_validation_error = validation_error or "Unknown validation error"
                if attempt_idx < MAX_REPAIR_RETRIES:
                    schema_retries += 1
                    repair_turns.extend(
                        [
                            LlmMessage(role="model", text=llm_resp.raw_text),
                            LlmMessage(
                                role="user",
                                text=(
                                    "Your previous JSON output failed strict validation:\n"
                                    f"{last_validation_error}\n\n"
                                    "Return a corrected strict JSON object matching the schema "
                                    "and citing only valid added/modified lines."
                                ),
                            ),
                        ]
                    )

            if validated_result is None:
                raise _ValidationExhaustedError(
                    f"Validation failed after {MAX_REPAIR_RETRIES + 1} attempts: "
                    f"{last_validation_error}"
                )
            result = validated_result

        total_latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        response_trace: dict[str, Any] = {
            "status": "COMPLETED",
            "run_id": lock.run_id,
            "short_circuit_reason": short_circuit_reason,
            "result": result.model_dump(),
            "attempts": [item.to_dict() for item in attempts],
            "totals": {
                "latency_ms": total_latency_ms,
                "input_tokens": total_input_tokens,
                "output_tokens": total_output_tokens,
                "estimated_cost_usd": total_cost_usd,
                "schema_retries": schema_retries,
            },
        }
        _write_s3_traces(
            s3_client=s3_client,
            bucket=artifacts_bucket,
            prefix=lock.s3_trace_prefix,
            raw_diff=raw_diff,
            request_trace=request_trace,
            response_trace=response_trace,
        )
        _mark_run_completed(
            dynamodb_client=dynamodb_client,
            table_name=table_name,
            lock=lock,
            result=result,
            latency_ms=total_latency_ms,
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            estimated_cost_usd=total_cost_usd,
            schema_retries=schema_retries,
            now_epoch=now_fn(),
        )
        emit_worker_emf(
            prompt_version=prompt_version,
            model_id=result.model_id,
            run_id=lock.run_id,
            status="COMPLETED",
            latency_ms=total_latency_ms,
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            estimated_cost_usd=total_cost_usd,
            schema_retries=schema_retries,
        )
        log_json(
            "INFO",
            "worker_run_completed",
            run_id=lock.run_id,
            owner=job.owner,
            repo=job.repo,
            pr_number=job.pr_number,
            commit_sha=job.commit_sha,
            prompt_version=prompt_version,
            model_id=result.model_id,
            verdict=result.verdict,
            finding_count=len(result.findings),
            latency_ms=total_latency_ms,
            schema_retries=schema_retries,
            s3_trace_prefix=lock.s3_trace_prefix,
        )
    except Exception as exc:
        total_latency_ms = max(1, int((time.perf_counter() - started) * 1000))
        failure_trace: dict[str, Any] = {
            "status": "FAILED",
            "run_id": lock.run_id,
            "error": str(exc),
            "attempts": [item.to_dict() for item in attempts],
            "totals": {
                "latency_ms": total_latency_ms,
                "input_tokens": total_input_tokens,
                "output_tokens": total_output_tokens,
                "estimated_cost_usd": total_cost_usd,
                "schema_retries": schema_retries,
            },
        }
        try:
            _write_s3_traces(
                s3_client=s3_client,
                bucket=artifacts_bucket,
                prefix=lock.s3_trace_prefix,
                raw_diff=raw_diff,
                request_trace=request_trace,
                response_trace=failure_trace,
            )
        except Exception as trace_exc:
            log_json(
                "WARNING",
                "worker_failure_trace_write_error",
                run_id=lock.run_id,
                error=str(trace_exc),
            )

        _mark_run_failed(
            dynamodb_client=dynamodb_client,
            table_name=table_name,
            lock=lock,
            error_message=str(exc),
            latency_ms=total_latency_ms,
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            estimated_cost_usd=total_cost_usd,
            schema_retries=schema_retries,
            now_epoch=now_fn(),
        )
        emit_worker_emf(
            prompt_version=prompt_version,
            model_id=effective_model_id,
            run_id=lock.run_id,
            status="FAILED",
            latency_ms=total_latency_ms,
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            estimated_cost_usd=total_cost_usd,
            schema_retries=schema_retries,
        )
        log_json(
            "ERROR",
            "worker_run_failed",
            run_id=lock.run_id,
            owner=job.owner,
            repo=job.repo,
            pr_number=job.pr_number,
            commit_sha=job.commit_sha,
            prompt_version=prompt_version,
            model_id=effective_model_id,
            error=str(exc),
            latency_ms=total_latency_ms,
            schema_retries=schema_retries,
        )
        raise


def process_sqs_event(
    event: dict[str, Any],
    *,
    dynamodb_client: DynamoDBClient | None = None,
    s3_client: S3Client | None = None,
    ssm_client: SSMClient | None = None,
    llm_client: LlmClient | None = None,
    github_http_client: httpx.Client | None = None,
    prompts_root: Path = PROMPTS_ROOT,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, list[dict[str, str]]]:
    """Process an SQS Lambda event batch and report retryable failures."""
    ddb = dynamodb_client or _get_dynamodb_client()
    s3 = s3_client or _get_s3_client()
    batch_item_failures: list[dict[str, str]] = []

    raw_records = event.get("Records", [])
    if not isinstance(raw_records, list):
        return {"batchItemFailures": []}

    for record in raw_records:
        if not isinstance(record, dict):
            continue
        message_id = str(record.get("messageId", ""))
        body = record.get("body")
        try:
            if not isinstance(body, str):
                raise ValueError("SQS record body must be a string")
            job = TriageJobMessage.model_validate_json(body)
            _process_single_job(
                job,
                dynamodb_client=ddb,
                s3_client=s3,
                ssm_client=ssm_client,
                llm_client=llm_client,
                github_http_client=github_http_client,
                prompts_root=prompts_root,
                now_fn=now_fn,
            )
        except Exception as exc:
            log_json(
                "ERROR",
                "worker_record_failed",
                message_id=message_id,
                error=str(exc),
            )
            if message_id:
                batch_item_failures.append({"itemIdentifier": message_id})

    return {"batchItemFailures": batch_item_failures}


def handler(event: dict[str, Any], context: object) -> dict[str, list[dict[str, str]]]:
    """AWS Lambda entrypoint for SQS defect analysis jobs."""
    _ = context
    return process_sqs_event(event)
