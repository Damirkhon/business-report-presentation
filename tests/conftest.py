"""Shared fixtures.

Tests never touch real BigQuery, Google APIs or Ollama. `bq.py` creates a BigQuery
client at import time, so a fake module is installed before anything imports it.
"""

import sys
import types

_fake_bq = types.ModuleType("bq")
_fake_bq.run_query = lambda sql, params: (_ for _ in ()).throw(  # type: ignore[attr-defined]
    RuntimeError("tests must not call BigQuery; monkeypatch reports.<type>.run_query")
)
sys.modules.setdefault("bq", _fake_bq)
