"""Strict Pydantic v2 schemas for PR defect triage and SQS job payloads."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

DefectCategory = Literal[
    "sql_injection",
    "auth_bypass",
    "race_condition",
    "n_plus_one",
    "unhandled_async_error",
    "iam_overprivileged",
    "resource_leak",
    "logic_bug",
]

Severity = Literal["critical", "high", "medium", "low"]

Verdict = Literal["pass", "flag"]

PrAction = Literal["opened", "synchronize", "reopened"]


class DefectFinding(BaseModel):
    """Single actionable defect cited to an added or modified line in the PR diff."""

    model_config = ConfigDict(extra="forbid")

    file_path: str = Field(min_length=1)
    line_number: int = Field(ge=1)
    category: DefectCategory
    severity: Severity
    confidence: float = Field(ge=0.0, le=1.0)
    summary: str = Field(min_length=1, max_length=240)
    suggested_fix: str = Field(min_length=1, max_length=500)


class LlmTriageOutput(BaseModel):
    """Schema enforced on raw LLM JSON responses via responseJsonSchema."""

    model_config = ConfigDict(extra="forbid")

    verdict: Verdict
    findings: list[DefectFinding] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def validate_verdict_matches_findings(self) -> LlmTriageOutput:
        if self.verdict == "pass" and self.findings:
            raise ValueError("verdict 'pass' requires an empty findings list")
        if self.verdict == "flag" and not self.findings:
            raise ValueError("verdict 'flag' requires at least one finding")
        return self


class TriageResult(BaseModel):
    """Authoritative PR triage result combining validated LLM output and worker metadata."""

    model_config = ConfigDict(extra="forbid")

    verdict: Verdict
    findings: list[DefectFinding] = Field(default_factory=list, max_length=10)
    prompt_version: str = Field(min_length=1)
    model_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_verdict_matches_findings(self) -> TriageResult:
        if self.verdict == "pass" and self.findings:
            raise ValueError("verdict 'pass' requires an empty findings list")
        if self.verdict == "flag" and not self.findings:
            raise ValueError("verdict 'flag' requires at least one finding")
        return self

    @classmethod
    def from_llm_output(
        cls,
        output: LlmTriageOutput,
        *,
        prompt_version: str,
        model_id: str,
    ) -> TriageResult:
        return cls(
            verdict=output.verdict,
            findings=output.findings,
            prompt_version=prompt_version,
            model_id=model_id,
        )


class TriageJobMessage(BaseModel):
    """Typed SQS payload shared between ingest_lambda and analysis_worker."""

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    pr_number: int = Field(ge=1)
    base_sha: str = Field(min_length=7, max_length=40)
    commit_sha: str = Field(min_length=7, max_length=40)
    action: PrAction
    delivery_id: str | None = None
    received_at: str = Field(min_length=1)
