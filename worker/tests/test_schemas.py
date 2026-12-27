"""Unit tests for strict Pydantic v2 schemas in worker.schemas."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from worker.schemas import DefectFinding, LlmTriageOutput, TriageJobMessage, TriageResult


def _sample_finding() -> DefectFinding:
    return DefectFinding(
        file_path="worker/app.py",
        line_number=42,
        category="sql_injection",
        severity="high",
        confidence=0.92,
        summary="Unsanitized user input interpolated into SQL query.",
        suggested_fix="Use parameterized SQL placeholders instead of f-string interpolation.",
    )


def test_llm_triage_output_pass_requires_empty_findings() -> None:
    clean = LlmTriageOutput(verdict="pass", findings=[])
    assert clean.verdict == "pass"
    assert clean.findings == []

    with pytest.raises(ValidationError, match="verdict 'pass' requires an empty findings list"):
        LlmTriageOutput(verdict="pass", findings=[_sample_finding()])


def test_llm_triage_output_flag_requires_findings() -> None:
    flagged = LlmTriageOutput(verdict="flag", findings=[_sample_finding()])
    assert flagged.verdict == "flag"
    assert len(flagged.findings) == 1

    with pytest.raises(ValidationError, match="verdict 'flag' requires at least one finding"):
        LlmTriageOutput(verdict="flag", findings=[])


def test_extra_fields_are_forbidden_across_all_models() -> None:
    with pytest.raises(ValidationError):
        LlmTriageOutput.model_validate(
            {"verdict": "pass", "findings": [], "prompt_version": "v1"},
        )

    with pytest.raises(ValidationError):
        DefectFinding.model_validate(
            {
                "file_path": "a.py",
                "line_number": 1,
                "category": "logic_bug",
                "severity": "low",
                "confidence": 0.5,
                "summary": "Off by one.",
                "suggested_fix": "Use <= instead of <.",
                "extra_key": "nope",
            }
        )

    with pytest.raises(ValidationError):
        TriageJobMessage.model_validate(
            {
                "run_id": "run-1",
                "owner": "acme",
                "repo": "demo",
                "pr_number": 12,
                "base_sha": "1111111",
                "commit_sha": "2222222",
                "action": "opened",
                "received_at": "2026-12-27T00:00:00Z",
                "unexpected": True,
            }
        )


def test_triage_result_from_llm_output_attaches_authoritative_metadata() -> None:
    llm_out = LlmTriageOutput(verdict="flag", findings=[_sample_finding()])
    result = TriageResult.from_llm_output(
        llm_out,
        prompt_version="v1",
        model_id="gemini-helium",
    )
    assert result.verdict == "flag"
    assert len(result.findings) == 1
    assert result.prompt_version == "v1"
    assert result.model_id == "gemini-helium"

    with pytest.raises(ValidationError, match="verdict 'pass' requires an empty findings list"):
        TriageResult(
            verdict="pass",
            findings=[_sample_finding()],
            prompt_version="v1",
            model_id="gemini-helium",
        )


def test_finding_bounds_and_max_ten_findings() -> None:
    with pytest.raises(ValidationError):
        DefectFinding(
            file_path="a.py",
            line_number=0,
            category="logic_bug",
            severity="medium",
            confidence=0.8,
            summary="bad line",
            suggested_fix="fix",
        )

    with pytest.raises(ValidationError):
        LlmTriageOutput(verdict="flag", findings=[_sample_finding() for _ in range(11)])
