"""Read-only ops API Lambda handler (Phase 1 scaffold stub)."""

from typing import Any


def handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    """Placeholder handler for GET /api/runs, GET /api/runs/{run_id}, and GET /api/evals."""
    _ = (event, context)
    return {"statusCode": 501, "body": '{"error":"not_implemented"}'}
