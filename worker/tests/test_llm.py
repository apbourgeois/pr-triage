"""Offline unit tests for worker.llm GeminiRestClient."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from worker.llm import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MODEL_ID,
    DEFAULT_THINKING_LEVEL,
    GEMINI_HTTP_TIMEOUT,
    GeminiRestClient,
    LlmMessage,
    LlmResponseError,
)
from worker.schemas import LlmTriageOutput


def test_gemini_client_sends_native_json_schema_thinking_level_and_no_legacy_params() -> None:
    captured_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "internal chain of thought", "thought": True},
                                {"text": '{"verdict":"pass",'},
                                {"text": '"findings":[]}'},
                            ],
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "candidatesTokenCount": 50,
                    "thoughtsTokenCount": 250,
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = GeminiRestClient(
            api_key="fake-gemini-key",
            http_client=http_client,
        )
        assert client.model_id == DEFAULT_MODEL_ID == "gemini-helium"
        assert client.thinking_level == DEFAULT_THINKING_LEVEL == "low"
        assert client.max_output_tokens == DEFAULT_MAX_OUTPUT_TOKENS == 4096
        assert GEMINI_HTTP_TIMEOUT.read == 25.0

        resp = client.generate(
            system_prompt="system rules",
            user_prompt="diff prompt",
            response_schema=LlmTriageOutput.model_json_schema(),
            repair_turns=[
                LlmMessage(role="model", text='{"bad":1}'),
                LlmMessage(role="user", text="fix schema"),
            ],
        )

    assert resp.raw_text == '{"verdict":"pass","findings":[]}'
    assert resp.input_tokens == 1000
    assert resp.thoughts_tokens == 250
    assert resp.output_tokens == 300
    assert resp.finish_reason == "STOP"
    # 1000/1M * 1.50 + 300/1M * 7.50 = 0.0015 + 0.00225 = 0.00375
    assert resp.estimated_cost_usd == pytest.approx(0.00375, abs=1e-6)

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert req["url"].endswith("/v1beta/models/gemini-helium:generateContent")
    assert req["headers"]["x-goog-api-key"] == "fake-gemini-key"
    gen_cfg = req["body"]["generationConfig"]
    assert gen_cfg["responseMimeType"] == "application/json"
    assert gen_cfg["responseJsonSchema"] == LlmTriageOutput.model_json_schema()
    assert gen_cfg["maxOutputTokens"] == 4096
    assert gen_cfg["thinkingConfig"] == {"thinkingLevel": "low"}
    for forbidden in ("temperature", "topP", "topK", "top_p", "top_k"):
        assert forbidden not in gen_cfg
    assert len(req["body"]["contents"]) == 3


def test_gemini_client_rejects_deprecated_25_models_and_invalid_thinking_levels() -> None:
    with pytest.raises(ValueError, match="Deprecated Gemini model ID"):
        GeminiRestClient(api_key="k", model_id="gemini-2.5-flash")

    with pytest.raises(ValueError, match="Invalid THINKING_LEVEL"):
        GeminiRestClient(api_key="k", thinking_level="turbo")


@pytest.mark.parametrize("finish_reason", ["MAX_TOKENS", "SAFETY", "RECITATION"])
def test_gemini_client_raises_on_abnormal_finish_reason(finish_reason: str) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": finish_reason,
                        "content": {"role": "model", "parts": [{"text": '{"verdict":"pass"'}]},
                    }
                ],
                "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 4096},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = GeminiRestClient(api_key="fake-key", http_client=http_client)
        with pytest.raises(LlmResponseError, match=finish_reason):
            client.generate(
                system_prompt="sys",
                user_prompt="usr",
                response_schema=LlmTriageOutput.model_json_schema(),
            )


def test_gemini_client_raises_when_only_thought_parts_are_returned() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "role": "model",
                            "parts": [{"text": "thinking only", "thought": True}],
                        },
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = GeminiRestClient(api_key="fake-key", http_client=http_client)
        with pytest.raises(LlmResponseError, match="no non-thought output text"):
            client.generate(
                system_prompt="sys",
                user_prompt="usr",
                response_schema=LlmTriageOutput.model_json_schema(),
            )
