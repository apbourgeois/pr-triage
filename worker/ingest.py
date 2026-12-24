"""GitHub webhook ingest Lambda handler (Phase 1 scaffold stub)."""

from typing import Any


def handler(event: dict[str, Any], context: object) -> dict[str, Any]:
    """Placeholder handler for POST /webhooks/github."""
    _ = (event, context)
    return {"statusCode": 501, "body": '{"error":"not_implemented"}'}
