"""Shared fixtures.

Tests never touch real BigQuery, Google APIs or Ollama. `bq.py` creates a BigQuery
client at import time, so a fake module is installed before anything imports it.
"""

import logging
import sys
import types
from collections.abc import Iterator

import pytest

_fake_bq = types.ModuleType("bq")
_fake_bq.run_query = lambda sql, params: (_ for _ in ()).throw(  # type: ignore[attr-defined]
    RuntimeError("tests must not call BigQuery; monkeypatch reports.<type>.run_query")
)
sys.modules.setdefault("bq", _fake_bq)


@pytest.fixture
def restore_logging() -> Iterator[None]:
    """For tests that call `obs.setup_logging`: it replaces the root logger's handlers (incl.
    pytest's caplog handlers) and sets a process-wide default transport. Put both back."""
    import obs

    root = logging.getLogger()
    handlers, level, transport = list(root.handlers), root.level, obs._default_transport
    try:
        yield
    finally:
        for handler in list(root.handlers):
            if handler not in handlers:
                handler.close()
            root.removeHandler(handler)
        for handler in handlers:
            root.addHandler(handler)
        root.setLevel(level)
        obs._default_transport = transport
