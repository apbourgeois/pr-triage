"""Offline tests for worker.ingest webhook validation and SQS enqueueing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

import boto3
import pytest
from moto import mock_aws

from worker import ingest
from worker.schemas import TriageJobMessage

WEBHOOK_SECRET = "test-github-webhook-secret"
SECRET_PARAM = "/pr-triage/github-webhook-secret"


def _sign(body_bytes: bytes, secret: str = WEBHOOK_SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _sample_pr_payload(action: str = "opened") -> dict[str, Any]:
    return {
        "action": action,
        "repository": {
            "name": "pr-triage",
            "owner": {"login": "octocat"},
        },
        "pull_request": {
            "number": 42,
            "base": {"sha": "1111111111111111111111111111111111111111"},
            "head": {"sha": "2222222222222222222222222222222222222222"},
        },
    }


def _setup_aws_resources(monkeypatch: pytest.MonkeyPatch) -> str:
    ingest.clear_caches()
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("WEBHOOK_SECRET_PARAM", SECRET_PARAM)

    ssm = boto3.client("ssm", region_name="us-east-1")
    ssm.put_parameter(Name=SECRET_PARAM, Value=WEBHOOK_SECRET, Type="SecureString")

    sqs = boto3.client("sqs", region_name="us-east-1")
    queue_url = sqs.create_queue(QueueName="triage-queue")["QueueUrl"]
    monkeypatch.setenv("QUEUE_URL", queue_url)
    return queue_url


@mock_aws
@pytest.mark.parametrize("action", ["opened", "synchronize", "reopened"])
def test_valid_pr_event_enqueues_job_with_base_and_head_sha(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    queue_url = _setup_aws_resources(monkeypatch)
    raw_body = json.dumps(_sample_pr_payload(action=action)).encode("utf-8")
    event: dict[str, Any] = {
        "headers": {
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "delivery-123",
            "X-Hub-Signature-256": _sign(raw_body),
        },
        "body": raw_body.decode("utf-8"),
        "isBase64Encoded": False,
    }

    resp = ingest.handler(event, object())
    assert resp["statusCode"] == 202
    body = json.loads(resp["body"])
    assert body["status"] == "accepted"
    assert body["base_sha"] == "1111111111111111111111111111111111111111"
    assert body["commit_sha"] == "2222222222222222222222222222222222222222"

    sqs = boto3.client("sqs", region_name="us-east-1")
    messages = sqs.receive_message(QueueUrl=queue_url).get("Messages", [])
    assert len(messages) == 1
    job = TriageJobMessage.model_validate_json(messages[0]["Body"])
    assert job.owner == "octocat"
    assert job.repo == "pr-triage"
    assert job.pr_number == 42
    assert job.action == action
    assert job.base_sha == "1111111111111111111111111111111111111111"
    assert job.commit_sha == "2222222222222222222222222222222222222222"
    assert job.delivery_id == "delivery-123"


@mock_aws
def test_base64_encoded_body_verifies_hmac_over_raw_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue_url = _setup_aws_resources(monkeypatch)
    raw_body = json.dumps(_sample_pr_payload(action="opened")).encode("utf-8")
    event: dict[str, Any] = {
        "headers": {
            "x-github-event": "pull_request",
            "x-hub-signature-256": _sign(raw_body),
        },
        "body": base64.b64encode(raw_body).decode("ascii"),
        "isBase64Encoded": True,
    }

    resp = ingest.handler(event, object())
    assert resp["statusCode"] == 202

    sqs = boto3.client("sqs", region_name="us-east-1")
    messages = sqs.receive_message(QueueUrl=queue_url).get("Messages", [])
    assert len(messages) == 1


@mock_aws
def test_invalid_or_missing_signature_returns_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue_url = _setup_aws_resources(monkeypatch)
    raw_body = json.dumps(_sample_pr_payload()).encode("utf-8")

    bad_event: dict[str, Any] = {
        "headers": {
            "X-GitHub-Event": "pull_request",
            "X-Hub-Signature-256": _sign(raw_body, secret="wrong-secret"),
        },
        "body": raw_body.decode("utf-8"),
        "isBase64Encoded": False,
    }
    assert ingest.handler(bad_event, object())["statusCode"] == 401

    missing_event: dict[str, Any] = {
        "headers": {"X-GitHub-Event": "pull_request"},
        "body": raw_body.decode("utf-8"),
        "isBase64Encoded": False,
    }
    assert ingest.handler(missing_event, object())["statusCode"] == 401

    sqs = boto3.client("sqs", region_name="us-east-1")
    assert sqs.receive_message(QueueUrl=queue_url).get("Messages", []) == []


@mock_aws
def test_non_pr_and_unsupported_pr_actions_return_200_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue_url = _setup_aws_resources(monkeypatch)

    ping_body = json.dumps({"zen": "Keep it logically awesome."}).encode("utf-8")
    ping_resp = ingest.handler(
        {
            "headers": {
                "X-GitHub-Event": "ping",
                "X-Hub-Signature-256": _sign(ping_body),
            },
            "body": ping_body.decode("utf-8"),
        },
        object(),
    )
    assert ping_resp["statusCode"] == 200
    assert json.loads(ping_resp["body"])["status"] == "ignored"

    closed_body = json.dumps(_sample_pr_payload(action="closed")).encode("utf-8")
    closed_resp = ingest.handler(
        {
            "headers": {
                "X-GitHub-Event": "pull_request",
                "X-Hub-Signature-256": _sign(closed_body),
            },
            "body": closed_body.decode("utf-8"),
        },
        object(),
    )
    assert closed_resp["statusCode"] == 200
    assert json.loads(closed_resp["body"])["reason"] == "unsupported_action"

    sqs = boto3.client("sqs", region_name="us-east-1")
    assert sqs.receive_message(QueueUrl=queue_url).get("Messages", []) == []
