"""Model-behaviour evals for slider-agent (not part of pytest; see evals/README.md).

Importing the agent pulls in the pipeline, and `bq.py` creates a BigQuery client at import
time. Evals must never touch BigQuery, so — like tests/conftest.py — a stand-in `bq` module is
installed before anything imports the real one.
"""

import sys
import types


def _no_bigquery(sql: str, params: list) -> list:
    raise RuntimeError("evals must not call BigQuery")


_fake_bq = types.ModuleType("bq")
_fake_bq.run_query = _no_bigquery  # type: ignore[attr-defined]
sys.modules.setdefault("bq", _fake_bq)  # tests/conftest.py may have installed its own fake
if hasattr(sys.modules["bq"], "client"):
    raise RuntimeError("the real bq module was imported before evals; import evals first")
