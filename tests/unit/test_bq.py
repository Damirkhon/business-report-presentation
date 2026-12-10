"""bq.run_query: the cost guard and its `bq_query` trace record (Phase 8 FR-5).

tests/conftest.py installs a fake `bq` module, because the real one builds a BigQuery client at
import. Here the real file is loaded under another name with `bigquery.Client` replaced by a
fake, so nothing reaches Google.
"""

import importlib.util
import json
import logging
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from google.cloud import bigquery

import obs

BQ_PY = Path(__file__).resolve().parents[2] / "bq.py"


class FakeJob:
    def __init__(self, scanned: int, rows: list[Any]) -> None:
        self.total_bytes_processed = scanned
        self._rows = rows

    def result(self) -> list[Any]:
        return self._rows


class FakeClient:
    def __init__(self, project: str) -> None:
        self.scanned = 0
        self.rows: list[Any] = []
        self.dry_runs: list[bool] = []

    def query(self, sql: str, job_config: Any) -> FakeJob:
        self.dry_runs.append(bool(job_config.dry_run))
        return FakeJob(self.scanned, self.rows)


@pytest.fixture
def real_bq(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setattr(bigquery, "Client", FakeClient)
    spec = importlib.util.spec_from_file_location("bq_under_test", BQ_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_query_logs_bq_query_with_bytes_rows_and_ms(
    real_bq: ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    real_bq.client.scanned = 3 * 1024**2
    real_bq.client.rows = [{"a": 1}, {"a": 2}]

    with obs.bind(run_id=20):
        rows = real_bq.run_query("SELECT 1", [])

    assert rows == [{"a": 1}, {"a": 2}]
    assert real_bq.client.dry_runs == [True, False]
    dry, trace = [r for r in caplog.records if r.name == "bq_under_test"]
    assert dry.getMessage() == "Would scan 3.0 MB"  # the dry-run line stays as it was
    assert getattr(dry, "event", None) is None
    data = json.loads(obs.JsonFormatter().format(trace))
    assert data["event"] == "bq_query"
    assert (data["bytes_scanned"], data["rows"], data["run_id"]) == (3 * 1024**2, 2, 20)
    assert isinstance(data["ms"], int)


def test_too_expensive_query_raises_without_bq_query_record(
    real_bq: ModuleType, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    real_bq.client.scanned = real_bq.MAX_BYTES + 1

    with pytest.raises(ValueError, match="too expensive"):
        real_bq.run_query("SELECT 1", [])

    assert real_bq.client.dry_runs == [True]
    records = [r for r in caplog.records if r.name == "bq_under_test"]
    assert [getattr(r, "event", None) for r in records] == [None]
