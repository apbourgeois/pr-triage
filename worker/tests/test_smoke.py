"""Offline smoke tests verifying the shared worker.<module>.handler namespace."""

from worker import analysis_worker, ingest, read_api


def test_lambda_handler_entrypoints_exist() -> None:
    assert callable(ingest.handler)
    assert callable(analysis_worker.handler)
    assert callable(read_api.handler)
