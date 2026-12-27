"""GitHub webhook ingest Lambda handler (POST /webhooks/github)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import boto3
from pydantic import ValidationError

from worker.schemas import PrAction, TriageJobMessage
from worker.telemetry import log_json

if TYPE_CHECKING:
    from mypy_boto3_sqs import SQSClient
    from mypy_boto3_ssm import SSMClient

SUPPORTED_PR_ACTIONS: frozenset[str] = frozenset({"opened", "synchronize", "reopened"})

_SSM_SECRET_CACHE: dict[str, str] = {}
_SSM_CLIENT: SSMClient | None = None
_SQS_CLIENT: SQSClient | None = None


def clear_caches() -> None:
    """Reset cold-start SSM/boto3 caches (intended for unit tests)."""
    global _SSM_CLIENT, _SQS_CLIENT
    _SSM_SECRET_CACHE.clear()
    _SSM_CLIENT = None
    _SQS_CLIENT = None


def _get_ssm_client() -> SSMClient:
    global _SSM_CLIENT
    if _SSM_CLIENT is None:
        _SSM_CLIENT = boto3.client("ssm")
    return _SSM_CLIENT


def _get_sqs_client() -> SQSClient:
    global _SQS_CLIENT
    if _SQS_CLIENT is None:
        _SQS_CLIENT = boto3.client("sqs")
    return _SQS_CLIENT


def _get_webhook_secret(param_name: str, *, ssm_client: SSMClient | None = None) -> str:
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


def _json_response(status_code: int, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(payload, separators=(",", ":")),
    }


def _normalize_headers(raw_headers: Any) -> dict[str, str]:
    if not isinstance(raw_headers, dict):
        return {}
    return {str(key).lower(): str(value) for key, value in raw_headers.items() if value is not None}


def _decode_raw_body(event: dict[str, Any]) -> bytes:
    body = event.get("body")
    if body is None:
        return b""
    if not isinstance(body, str):
        raise ValueError("Event body must be a string")
    if bool(event.get("isBase64Encoded", False)):
        try:
            return base64.b64decode(body, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("Invalid base64-encoded body") from exc
    return body.encode("utf-8")


def verify_github_signature(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    """Verify GitHub X-Hub-Signature-256 HMAC header using constant-time comparison."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    expected = f"sha256={digest}"
    return hmac.compare_digest(signature_header, expected)


def _extract_job_message(
    payload: dict[str, Any],
    *,
    action: PrAction,
    delivery_id: str | None,
) -> TriageJobMessage:
    pull_request = payload.get("pull_request")
    repository = payload.get("repository")
    if not isinstance(pull_request, dict) or not isinstance(repository, dict):
        raise ValueError("Missing 'pull_request' or 'repository' object in payload")

    repo_owner = repository.get("owner")
    pr_base = pull_request.get("base")
    pr_head = pull_request.get("head")
    if (
        not isinstance(repo_owner, dict)
        or not isinstance(pr_base, dict)
        or not isinstance(pr_head, dict)
    ):
        raise ValueError("Missing repository.owner, pull_request.base, or pull_request.head")

    owner = repo_owner.get("login")
    repo = repository.get("name")
    pr_number = pull_request.get("number")
    base_sha = pr_base.get("sha")
    commit_sha = pr_head.get("sha")

    if isinstance(pr_number, bool) or not isinstance(pr_number, int):
        raise ValueError("pull_request.number must be an integer")

    return TriageJobMessage(
        run_id=str(uuid.uuid4()),
        owner=owner if isinstance(owner, str) else "",
        repo=repo if isinstance(repo, str) else "",
        pr_number=pr_number,
        base_sha=base_sha if isinstance(base_sha, str) else "",
        commit_sha=commit_sha if isinstance(commit_sha, str) else "",
        action=action,
        delivery_id=delivery_id,
        received_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    )


def handle_webhook(
    event: dict[str, Any],
    *,
    ssm_client: SSMClient | None = None,
    sqs_client: SQSClient | None = None,
) -> dict[str, Any]:
    """Validate GitHub webhook signature and payload, then enqueue actionable PR jobs."""
    headers = _normalize_headers(event.get("headers"))
    delivery_id = headers.get("x-github-delivery")
    github_event = headers.get("x-github-event", "")
    signature = headers.get("x-hub-signature-256")

    try:
        raw_body = _decode_raw_body(event)
    except ValueError as exc:
        log_json(
            "WARNING",
            "ingest_invalid_body",
            delivery_id=delivery_id,
            error=str(exc),
        )
        return _json_response(400, {"error": "invalid_body"})

    secret_param = os.environ["WEBHOOK_SECRET_PARAM"]
    webhook_secret = _get_webhook_secret(secret_param, ssm_client=ssm_client)
    if not verify_github_signature(raw_body, signature, webhook_secret):
        log_json(
            "WARNING",
            "ingest_invalid_signature",
            delivery_id=delivery_id,
            github_event=github_event,
        )
        return _json_response(401, {"error": "invalid_signature"})

    if github_event != "pull_request":
        log_json(
            "INFO",
            "ingest_ignored_event",
            delivery_id=delivery_id,
            github_event=github_event,
        )
        return _json_response(
            200,
            {"status": "ignored", "reason": "unsupported_event", "event": github_event},
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        log_json("WARNING", "ingest_invalid_json", delivery_id=delivery_id)
        return _json_response(400, {"error": "invalid_json"})

    if not isinstance(payload, dict):
        log_json("WARNING", "ingest_invalid_payload_type", delivery_id=delivery_id)
        return _json_response(400, {"error": "invalid_payload"})

    raw_action = payload.get("action")
    action: PrAction
    if raw_action == "opened":
        action = "opened"
    elif raw_action == "synchronize":
        action = "synchronize"
    elif raw_action == "reopened":
        action = "reopened"
    else:
        log_json(
            "INFO",
            "ingest_ignored_action",
            delivery_id=delivery_id,
            action=str(raw_action),
        )
        return _json_response(
            200,
            {"status": "ignored", "reason": "unsupported_action", "action": str(raw_action)},
        )

    try:
        job = _extract_job_message(payload, action=action, delivery_id=delivery_id)
    except (ValueError, ValidationError) as exc:
        log_json(
            "WARNING",
            "ingest_invalid_pr_payload",
            delivery_id=delivery_id,
            error=str(exc),
        )
        return _json_response(400, {"error": "invalid_pr_payload"})

    queue_url = os.environ["QUEUE_URL"]
    sqs = sqs_client or _get_sqs_client()
    sqs.send_message(QueueUrl=queue_url, MessageBody=job.model_dump_json())

    log_json(
        "INFO",
        "ingest_enqueued",
        run_id=job.run_id,
        delivery_id=delivery_id,
        owner=job.owner,
        repo=job.repo,
        pr_number=job.pr_number,
        base_sha=job.base_sha,
        commit_sha=job.commit_sha,
        action=job.action,
    )
    return _json_response(
        202,
        {
            "status": "accepted",
            "run_id": job.run_id,
            "owner": job.owner,
            "repo": job.repo,
            "pr_number": job.pr_number,
            "base_sha": job.base_sha,
            "commit_sha": job.commit_sha,
        },
    )


def handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    """AWS Lambda entrypoint for POST /webhooks/github."""
    _ = context
    return handle_webhook(event)
