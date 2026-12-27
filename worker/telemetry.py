"""Structured JSON logging and CloudWatch Embedded Metric Format (EMF) emission."""

from __future__ import annotations

import json
import sys
import time
from typing import Any

EMF_NAMESPACE = "PrTriage/Worker"


def log_json(level: str, event: str, **fields: Any) -> None:
    """Emit a single-line structured JSON log record to stdout."""
    record: dict[str, Any] = {
        "timestamp_ms": int(time.time() * 1000),
        "level": level,
        "event": event,
        **fields,
    }
    sys.stdout.write(json.dumps(record, default=str, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def emit_worker_emf(
    *,
    prompt_version: str,
    model_id: str,
    run_id: str,
    status: str,
    latency_ms: int,
    input_tokens: int,
    output_tokens: int,
    estimated_cost_usd: float,
    schema_retries: int,
    timestamp_ms: int | None = None,
) -> dict[str, Any]:
    """Emit a CloudWatch EMF record for analysis_worker run metrics."""
    emf_payload: dict[str, Any] = {
        "_aws": {
            "Timestamp": timestamp_ms if timestamp_ms is not None else int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": EMF_NAMESPACE,
                    "Dimensions": [["PromptVersion", "ModelId"]],
                    "Metrics": [
                        {"Name": "latency_ms", "Unit": "Milliseconds"},
                        {"Name": "input_tokens", "Unit": "Count"},
                        {"Name": "output_tokens", "Unit": "Count"},
                        {"Name": "estimated_cost_usd", "Unit": "None"},
                        {"Name": "schema_retries", "Unit": "Count"},
                    ],
                }
            ],
        },
        "PromptVersion": prompt_version,
        "ModelId": model_id,
        "run_id": run_id,
        "status": status,
        "latency_ms": latency_ms,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "estimated_cost_usd": estimated_cost_usd,
        "schema_retries": schema_retries,
    }
    sys.stdout.write(json.dumps(emf_payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return emf_payload
