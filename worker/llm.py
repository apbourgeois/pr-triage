"""Provider-agnostic LLM client protocol and Gemini Developer API REST implementation."""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx

DEFAULT_MODEL_ID = "gemini-helium"
DEFAULT_THINKING_LEVEL = "low"
DEFAULT_MAX_OUTPUT_TOKENS = 4096
GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_HTTP_TIMEOUT = httpx.Timeout(25.0)

VALID_THINKING_LEVELS: frozenset[str] = frozenset({"minimal", "low", "medium", "high", "xhigh"})

# (input_usd_per_1m_tokens, output_usd_per_1m_tokens)
MODEL_PRICING_PER_MILLION_USD: dict[str, tuple[float, float]] = {
    "gemini-helium": (1.50, 7.50),
}
DEFAULT_PRICING_PER_MILLION_USD: tuple[float, float] = (1.50, 7.50)


class LlmResponseError(RuntimeError):
    """Raised when an LLM API call fails or returns an unusable response."""


@dataclass(frozen=True)
class LlmMessage:
    """Conversation turn passed during bounded schema/hunk repair retries."""

    role: Literal["user", "model"]
    text: str


@dataclass(frozen=True)
class LlmResponse:
    """Normalized LLM inference response with token, cost, and latency telemetry."""

    raw_text: str
    input_tokens: int
    output_tokens: int
    thoughts_tokens: int
    estimated_cost_usd: float
    latency_ms: int
    finish_reason: str | None
    raw_payload: dict[str, Any]


class LlmClient(Protocol):
    """Provider-agnostic LLM inference interface for analysis_worker."""

    @property
    def model_id(self) -> str: ...

    @property
    def thinking_level(self) -> str: ...

    @property
    def max_output_tokens(self) -> int: ...

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        repair_turns: Sequence[LlmMessage] = (),
    ) -> LlmResponse: ...


def estimate_cost_usd(model_id: str, input_tokens: int, output_tokens: int) -> float:
    """Estimate USD cost for a call given input and billable output token counts."""
    input_rate, output_rate = MODEL_PRICING_PER_MILLION_USD.get(
        model_id,
        DEFAULT_PRICING_PER_MILLION_USD,
    )
    cost = (input_tokens / 1_000_000.0) * input_rate + (output_tokens / 1_000_000.0) * output_rate
    return round(cost, 6)


def _extract_gemini_text_and_reason(
    payload: dict[str, Any],
    *,
    model_id: str,
) -> tuple[str, str | None]:
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        prompt_feedback = payload.get("promptFeedback")
        block_reason = (
            prompt_feedback.get("blockReason") if isinstance(prompt_feedback, dict) else None
        )
        raise LlmResponseError(
            f"Gemini returned no candidates (model={model_id}, block_reason={block_reason})"
        )

    first_candidate = candidates[0]
    if not isinstance(first_candidate, dict):
        raise LlmResponseError(f"Gemini candidate[0] is malformed (model={model_id})")

    raw_finish_reason = first_candidate.get("finishReason")
    finish_reason = str(raw_finish_reason) if raw_finish_reason is not None else None
    if finish_reason is not None and finish_reason != "STOP":
        raise LlmResponseError(
            f"Gemini generation terminated abnormally (model={model_id}, "
            f"finish_reason={finish_reason})"
        )

    content = first_candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        raise LlmResponseError(
            f"Gemini candidate[0] missing content.parts (model={model_id}, "
            f"finish_reason={finish_reason})"
        )

    text_chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if bool(part.get("thought", False)):
            continue
        text_value = part.get("text")
        if isinstance(text_value, str):
            text_chunks.append(text_value)

    output_text = "".join(text_chunks).strip()
    if not output_text:
        raise LlmResponseError(
            f"Gemini response contained no non-thought output text (model={model_id}, "
            f"finish_reason={finish_reason})"
        )

    return output_text, finish_reason


class GeminiRestClient:
    """Direct REST client for the Gemini Developer API generateContent endpoint."""

    def __init__(
        self,
        *,
        api_key: str,
        model_id: str = DEFAULT_MODEL_ID,
        thinking_level: str = DEFAULT_THINKING_LEVEL,
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        base_url: str = GEMINI_API_BASE_URL,
        timeout: httpx.Timeout = GEMINI_HTTP_TIMEOUT,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("Gemini API key must be non-empty")
        if model_id.startswith("gemini-2.5"):
            raise ValueError(f"Deprecated Gemini model ID is not allowed: {model_id}")
        normalized_level = thinking_level.strip().lower()
        if normalized_level not in VALID_THINKING_LEVELS:
            raise ValueError(
                f"Invalid THINKING_LEVEL '{thinking_level}'; expected one of "
                f"{sorted(VALID_THINKING_LEVELS)}"
            )
        if max_output_tokens < 1:
            raise ValueError("max_output_tokens must be >= 1")

        self._api_key = api_key
        self._model_id = model_id
        self._thinking_level = normalized_level
        self._max_output_tokens = max_output_tokens
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._http_client = http_client

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def thinking_level(self) -> str:
        return self._thinking_level

    @property
    def max_output_tokens(self) -> int:
        return self._max_output_tokens

    def generate(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: dict[str, Any],
        repair_turns: Sequence[LlmMessage] = (),
    ) -> LlmResponse:
        contents: list[dict[str, Any]] = [
            {"role": "user", "parts": [{"text": user_prompt}]},
        ]
        for turn in repair_turns:
            contents.append({"role": turn.role, "parts": [{"text": turn.text}]})

        request_body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": response_schema,
                "maxOutputTokens": self._max_output_tokens,
                "thinkingConfig": {"thinkingLevel": self._thinking_level},
            },
        }

        url = f"{self._base_url}/models/{self._model_id}:generateContent"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }

        started = time.perf_counter()
        try:
            if self._http_client is not None:
                response = self._http_client.post(
                    url,
                    headers=headers,
                    json=request_body,
                    timeout=self._timeout,
                )
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    response = client.post(url, headers=headers, json=request_body)
        except httpx.HTTPError as exc:
            raise LlmResponseError(
                f"Gemini HTTP request failed (model={self._model_id}): {exc}"
            ) from exc
        latency_ms = max(1, int((time.perf_counter() - started) * 1000))

        if response.status_code >= 400:
            snippet = response.text[:300]
            raise LlmResponseError(
                f"Gemini API returned HTTP {response.status_code} (model={self._model_id}): "
                f"{snippet}"
            )

        try:
            raw_payload = response.json()
        except ValueError as exc:
            raise LlmResponseError(
                f"Gemini API returned invalid JSON envelope (model={self._model_id})"
            ) from exc

        if not isinstance(raw_payload, dict):
            raise LlmResponseError(
                f"Gemini API JSON envelope is not an object (model={self._model_id})"
            )

        output_text, finish_reason = _extract_gemini_text_and_reason(
            raw_payload,
            model_id=self._model_id,
        )

        usage = raw_payload.get("usageMetadata")
        if not isinstance(usage, dict):
            usage = {}

        input_tokens = int(usage.get("promptTokenCount") or 0)
        candidates_tokens = int(usage.get("candidatesTokenCount") or 0)
        thoughts_tokens = int(usage.get("thoughtsTokenCount") or 0)
        # Billable output includes both candidate text tokens and reasoning/thought tokens.
        output_tokens = candidates_tokens + thoughts_tokens

        return LlmResponse(
            raw_text=output_text,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            thoughts_tokens=thoughts_tokens,
            estimated_cost_usd=estimate_cost_usd(self._model_id, input_tokens, output_tokens),
            latency_ms=latency_ms,
            finish_reason=finish_reason,
            raw_payload=raw_payload,
        )
