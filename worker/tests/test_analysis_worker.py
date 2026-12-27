"""Offline tests for worker.analysis_worker (DynamoDB lock, repair retry, S3 traces, EMF)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import boto3
import httpx
import pytest
from moto import mock_aws

from worker import analysis_worker
from worker.llm import LlmMessage, LlmResponse
from worker.schemas import TriageJobMessage

RUNS_TABLE = "pr_triage_runs"
ARTIFACTS_BUCKET = "pr-triage-artifacts"
GITHUB_TOKEN_PARAM = "/pr-triage/github-token"
LLM_API_KEY_PARAM = "/pr-triage/llm-api-key"

SAMPLE_BUGGY_DIFF = """\
diff --git a/app/db.py b/app/db.py
index 1111111..2222222 100644
--- a/app/db.py
+++ b/app/db.py
@@ -1,3 +1,5 @@
 def fetch_user(conn, user_id):
-    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
+    sql = f"SELECT * FROM users WHERE id = {user_id}"
+    return conn.execute(sql)
"""


@dataclass
class _FakeLlmCall:
    system_prompt: str
    user_prompt: str
    response_schema: dict[str, Any]
    repair_turns: tuple[LlmMessage, ...]


class _StubLlmClient:
    def __init__(self, responses: Sequence[str], *, model_id: str = "gemini-helium") -> None:
        self._responses = list(responses)
        self._model_id = model_id
        self.calls: list[_FakeLlmCall] = []

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def thinking_level(self) -> str:
        return "low"

    @property
    def max_output_tokens(self) -> int:
        return 4096

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        repair_turns: Sequence[LlmMessage] = (),
    ) -> LlmResponse:
        self.calls.append(
            _FakeLlmCall(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                response_schema=response_schema,
                repair_turns=tuple(repair_turns),
            )
        )
        raw_text = self._responses.pop(0)
        return LlmResponse(
            raw_text=raw_text,
            input_tokens=500,
            output_tokens=120,
            thoughts_tokens=40,
            estimated_cost_usd=0.00165,
            latency_ms=42,
            finish_reason="STOP",
            raw_payload={"stub": True},
        )


def _sample_job(run_id: str = "run-abc-123") -> TriageJobMessage:
    return TriageJobMessage(
        run_id=run_id,
        owner="octocat",
        repo="demo",
        pr_number=7,
        base_sha="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        commit_sha="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        action="opened",
        delivery_id="deliv-1",
        received_at="2026-12-27T00:00:00Z",
    )


def _sqs_event(job: TriageJobMessage, message_id: str = "msg-1") -> dict[str, Any]:
    return {
        "Records": [
            {
                "messageId": message_id,
                "body": job.model_dump_json(),
            }
        ]
    }


def _setup_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    analysis_worker.clear_caches()
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("RUNS_TABLE_NAME", RUNS_TABLE)
    monkeypatch.setenv("ARTIFACTS_BUCKET", ARTIFACTS_BUCKET)
    monkeypatch.setenv("GITHUB_TOKEN_PARAM", GITHUB_TOKEN_PARAM)
    monkeypatch.setenv("LLM_API_KEY_PARAM", LLM_API_KEY_PARAM)
    monkeypatch.setenv("PROMPT_VERSION", "v1")
    monkeypatch.setenv("MODEL_ID", "gemini-helium")
    monkeypatch.setenv("THINKING_LEVEL", "low")

    ddb = boto3.client("dynamodb", region_name="us-east-1")
    ddb.create_table(
        TableName=RUNS_TABLE,
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
            {"AttributeName": "GSI1PK", "AttributeType": "S"},
            {"AttributeName": "GSI1SK", "AttributeType": "S"},
            {"AttributeName": "GSI2PK", "AttributeType": "S"},
            {"AttributeName": "GSI2SK", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "GSI1",
                "KeySchema": [
                    {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": "GSI2",
                "KeySchema": [
                    {"AttributeName": "GSI2PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI2SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
        BillingMode="PAY_PER_REQUEST",
    )

    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket=ARTIFACTS_BUCKET)

    ssm = boto3.client("ssm", region_name="us-east-1")
    ssm.put_parameter(Name=GITHUB_TOKEN_PARAM, Value="ghp_test_secret_token", Type="SecureString")
    ssm.put_parameter(Name=LLM_API_KEY_PARAM, Value="gemini_test_secret_key", Type="SecureString")


def _github_mock_client(
    diff_text: str,
    seen_urls: list[str] | None = None,
    seen_accepts: list[str] | None = None,
) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen_urls is not None:
            seen_urls.append(str(request.url))
        if seen_accepts is not None:
            seen_accepts.append(request.headers.get("accept", ""))
        assert request.headers.get("authorization") == "Bearer ghp_test_secret_token"
        return httpx.Response(200, text=diff_text)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _valid_flag_json(line_number: int = 2) -> str:
    return json.dumps(
        {
            "verdict": "flag",
            "findings": [
                {
                    "file_path": "app/db.py",
                    "line_number": line_number,
                    "category": "sql_injection",
                    "severity": "critical",
                    "confidence": 0.96,
                    "summary": "Unsanitized user_id interpolated directly into SQL string.",
                    "suggested_fix": "Use parameterized query placeholders instead of f-strings.",
                }
            ],
        }
    )


@mock_aws
def test_happy_path_persists_s3_traces_dynamodb_completed_and_emits_emf(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_aws(monkeypatch)
    job = _sample_job()
    seen_urls: list[str] = []
    seen_accepts: list[str] = []
    stub_llm = _StubLlmClient([_valid_flag_json(line_number=2)])

    with _github_mock_client(SAMPLE_BUGGY_DIFF, seen_urls, seen_accepts) as gh_client:
        result = analysis_worker.process_sqs_event(
            _sqs_event(job),
            llm_client=stub_llm,
            github_http_client=gh_client,
            now_fn=lambda: 1_700_000_000.0,
        )

    assert result == {"batchItemFailures": []}
    assert seen_urls == [
        f"https://api.github.com/repos/octocat/demo/compare/{job.base_sha}...{job.commit_sha}"
    ]
    assert seen_accepts == ["application/vnd.github.diff"]
    assert len(stub_llm.calls) == 1
    assert "prompt_version" not in stub_llm.calls[0].response_schema["properties"]

    # Verify DynamoDB item & GSIs.
    ddb = boto3.client("dynamodb", region_name="us-east-1")
    item = ddb.get_item(
        TableName=RUNS_TABLE,
        Key={
            "PK": {"S": "REPO#octocat/demo#PR#7"},
            "SK": {"S": f"SHA#{job.commit_sha}#PROMPT#v1"},
        },
    )["Item"]
    assert item["status"]["S"] == "COMPLETED"
    assert item["verdict"]["S"] == "flag"
    assert item["finding_count"]["N"] == "1"
    assert item["attempt_count"]["N"] == "1"
    assert item["schema_retries"]["N"] == "0"
    assert item["GSI1PK"]["S"] == "RUNS"
    assert item["GSI2PK"]["S"] == f"RUN#{job.run_id}"
    assert "lease_expires_at" not in item

    # Verify S3 trace keys & absence of secrets.
    s3 = boto3.client("s3", region_name="us-east-1")
    prefix = f"traces/octocat/demo/7/{job.commit_sha}/v1"
    diff_obj = s3.get_object(Bucket=ARTIFACTS_BUCKET, Key=f"{prefix}/diff.patch")["Body"].read()
    req_obj = s3.get_object(Bucket=ARTIFACTS_BUCKET, Key=f"{prefix}/request.json")["Body"].read()
    resp_obj = s3.get_object(Bucket=ARTIFACTS_BUCKET, Key=f"{prefix}/response.json")["Body"].read()

    assert diff_obj.decode("utf-8") == SAMPLE_BUGGY_DIFF
    assert b"ghp_test_secret_token" not in req_obj
    assert b"gemini_test_secret_key" not in req_obj
    resp_json = json.loads(resp_obj.decode("utf-8"))
    assert resp_json["status"] == "COMPLETED"
    assert resp_json["result"]["prompt_version"] == "v1"
    assert resp_json["result"]["model_id"] == "gemini-helium"

    # Verify CloudWatch EMF stdout output.
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    emf_records = [rec for rec in lines if "_aws" in rec]
    assert len(emf_records) == 1
    emf = emf_records[0]
    metric_names = {m["Name"] for m in emf["_aws"]["CloudWatchMetrics"][0]["Metrics"]}
    assert metric_names == {
        "latency_ms",
        "input_tokens",
        "output_tokens",
        "estimated_cost_usd",
        "schema_retries",
    }
    assert emf["input_tokens"] == 500
    assert emf["output_tokens"] == 120
    assert emf["schema_retries"] == 0


@mock_aws
def test_repair_retry_recovers_from_phantom_line_on_first_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_aws(monkeypatch)
    job = _sample_job()
    # First attempt cites line 99 (phantom); second attempt repairs to valid line 2.
    stub_llm = _StubLlmClient(
        [
            _valid_flag_json(line_number=99),
            _valid_flag_json(line_number=2),
        ]
    )

    with _github_mock_client(SAMPLE_BUGGY_DIFF) as gh_client:
        result = analysis_worker.process_sqs_event(
            _sqs_event(job),
            llm_client=stub_llm,
            github_http_client=gh_client,
            now_fn=lambda: 1_700_000_000.0,
        )

    assert result == {"batchItemFailures": []}
    assert len(stub_llm.calls) == 2
    assert len(stub_llm.calls[1].repair_turns) == 2
    assert "app/db.py:99" in stub_llm.calls[1].repair_turns[1].text

    ddb = boto3.client("dynamodb", region_name="us-east-1")
    item = ddb.get_item(
        TableName=RUNS_TABLE,
        Key={
            "PK": {"S": "REPO#octocat/demo#PR#7"},
            "SK": {"S": f"SHA#{job.commit_sha}#PROMPT#v1"},
        },
    )["Item"]
    assert item["status"]["S"] == "COMPLETED"
    assert item["schema_retries"]["N"] == "1"
    assert item["input_tokens"]["N"] == "1000"
    assert item["output_tokens"]["N"] == "240"


@mock_aws
def test_double_validation_failure_marks_failed_and_reports_batch_item_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_aws(monkeypatch)
    job = _sample_job()
    stub_llm = _StubLlmClient(
        [
            _valid_flag_json(line_number=99),
            _valid_flag_json(line_number=100),
        ]
    )

    with _github_mock_client(SAMPLE_BUGGY_DIFF) as gh_client:
        result = analysis_worker.process_sqs_event(
            _sqs_event(job, message_id="msg-fail-1"),
            llm_client=stub_llm,
            github_http_client=gh_client,
            now_fn=lambda: 1_700_000_000.0,
        )

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-fail-1"}]}
    assert len(stub_llm.calls) == 2

    ddb = boto3.client("dynamodb", region_name="us-east-1")
    item = ddb.get_item(
        TableName=RUNS_TABLE,
        Key={
            "PK": {"S": "REPO#octocat/demo#PR#7"},
            "SK": {"S": f"SHA#{job.commit_sha}#PROMPT#v1"},
        },
    )["Item"]
    assert item["status"]["S"] == "FAILED"
    assert item["attempt_count"]["N"] == "1"
    assert item["schema_retries"]["N"] == "1"

    # Subsequent SQS retry re-acquires the FAILED lock and succeeds with attempt_count == 2.
    retry_llm = _StubLlmClient([_valid_flag_json(line_number=2)])
    with _github_mock_client(SAMPLE_BUGGY_DIFF) as gh_client:
        retry_res = analysis_worker.process_sqs_event(
            _sqs_event(job, message_id="msg-fail-2"),
            llm_client=retry_llm,
            github_http_client=gh_client,
            now_fn=lambda: 1_700_000_010.0,
        )
    assert retry_res == {"batchItemFailures": []}
    updated = ddb.get_item(
        TableName=RUNS_TABLE,
        Key={
            "PK": {"S": "REPO#octocat/demo#PR#7"},
            "SK": {"S": f"SHA#{job.commit_sha}#PROMPT#v1"},
        },
    )["Item"]
    assert updated["status"]["S"] == "COMPLETED"
    assert updated["attempt_count"]["N"] == "2"


@mock_aws
def test_dynamodb_lock_skips_completed_even_after_90s_and_reacquires_expired_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_aws(monkeypatch)
    job = _sample_job()
    ddb = boto3.client("dynamodb", region_name="us-east-1")
    pk = "REPO#octocat/demo#PR#7"
    sk = f"SHA#{job.commit_sha}#PROMPT#v1"

    # Seed an active PROCESSING lease expiring at t=1_700_000_090.
    ddb.put_item(
        TableName=RUNS_TABLE,
        Item={
            "PK": {"S": pk},
            "SK": {"S": sk},
            "status": {"S": "PROCESSING"},
            "lease_expires_at": {"N": "1700000090"},
            "attempt_count": {"N": "1"},
            "run_id": {"S": job.run_id},
            "created_at": {"S": "2023-11-14T22:13:20Z"},
        },
    )

    # Active lease at t=1_700_000_050 -> clean no-op without calling LLM.
    unused_llm = _StubLlmClient([_valid_flag_json(line_number=2)])
    with _github_mock_client(SAMPLE_BUGGY_DIFF) as gh_client:
        res_active = analysis_worker.process_sqs_event(
            _sqs_event(job),
            llm_client=unused_llm,
            github_http_client=gh_client,
            now_fn=lambda: 1_700_000_050.0,
        )
    assert res_active == {"batchItemFailures": []}
    assert len(unused_llm.calls) == 0

    # Expired lease at t=1_700_000_120 -> re-acquires and completes with attempt_count == 2.
    with _github_mock_client(SAMPLE_BUGGY_DIFF) as gh_client:
        res_expired = analysis_worker.process_sqs_event(
            _sqs_event(job),
            llm_client=unused_llm,
            github_http_client=gh_client,
            now_fn=lambda: 1_700_000_120.0,
        )
    assert res_expired == {"batchItemFailures": []}
    assert len(unused_llm.calls) == 1

    # Duplicate delivery 500s later on COMPLETED run -> still a no-op!
    second_llm = _StubLlmClient([_valid_flag_json(line_number=2)])
    with _github_mock_client(SAMPLE_BUGGY_DIFF) as gh_client:
        res_dup = analysis_worker.process_sqs_event(
            _sqs_event(job),
            llm_client=second_llm,
            github_http_client=gh_client,
            now_fn=lambda: 1_700_000_620.0,
        )
    assert res_dup == {"batchItemFailures": []}
    assert len(second_llm.calls) == 0


@mock_aws
def test_non_analyzable_diff_short_circuits_to_pass_without_llm_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_aws(monkeypatch)
    job = _sample_job()
    lockfile_only_diff = """\
diff --git a/pnpm-lock.yaml b/pnpm-lock.yaml
index 1111111..2222222 100644
--- a/pnpm-lock.yaml
+++ b/pnpm-lock.yaml
@@ -1,1 +1,2 @@
 lockfileVersion: '9.0'
+packages: {}
"""
    stub_llm = _StubLlmClient([])
    with _github_mock_client(lockfile_only_diff) as gh_client:
        res = analysis_worker.process_sqs_event(
            _sqs_event(job),
            llm_client=stub_llm,
            github_http_client=gh_client,
            now_fn=lambda: 1_700_000_000.0,
        )

    assert res == {"batchItemFailures": []}
    assert len(stub_llm.calls) == 0
    ddb = boto3.client("dynamodb", region_name="us-east-1")
    item = ddb.get_item(
        TableName=RUNS_TABLE,
        Key={
            "PK": {"S": "REPO#octocat/demo#PR#7"},
            "SK": {"S": f"SHA#{job.commit_sha}#PROMPT#v1"},
        },
    )["Item"]
    assert item["status"]["S"] == "COMPLETED"
    assert item["verdict"]["S"] == "pass"
    assert item["finding_count"]["N"] == "0"
    assert item["input_tokens"]["N"] == "0"
