"""Structured logging: context fields on every record, JSON lines in files (Phase 8).

Spec: `docs/features/observability/SPEC.md`. A transport binds who is asking once
(`bind(transport=..., conversation=...)`); the run binds its own fields. Every record logged
inside that scope carries them, also in worker threads (`asyncio.to_thread`) and tasks
created inside it, because both copy the current `contextvars` context.

Trace records are ordinary log records with an `event` name and a few fields
(`event(log, "turn", steps=2, ...)`). Files get one JSON object per line; stderr stays text
unless `LOG_FORMAT=json`. `python -m logview` reads the files.

A flat module at the root, like `formatting.py`, so `pipeline.py` can use it without
importing `agent/`. Stdlib only.
"""

import contextvars
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

FIELDS = ("transport", "conversation", "run_id", "report_type", "month")
TRACE_TEXT_CHARS = 200
ROOT = Path(__file__).resolve().parent

_vars: dict[str, contextvars.ContextVar[Any]] = {
    name: contextvars.ContextVar(f"obs_{name}", default=None) for name in FIELDS
}
_default_transport: str | None = None  # set by setup_logging; for threads we didn't start


# --- context -------------------------------------------------------------------------------


@contextmanager
def bind(**fields: Any) -> Iterator[None]:
    """Set context fields for the duration of the block; restored on exit (even on error)."""
    unknown = set(fields) - set(FIELDS)
    if unknown:
        raise ValueError(f"unknown context fields: {sorted(unknown)}")
    tokens = [(_vars[k], _vars[k].set(v)) for k, v in fields.items()]
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def current() -> dict[str, Any]:
    """The context fields that are set, e.g. {"transport": "slack", "run_id": 20}."""
    fields = {k: v for k, var in _vars.items() if (v := var.get()) is not None}
    if "transport" not in fields and _default_transport is not None:
        fields["transport"] = _default_transport
    return fields


# Every record gets `ctx` when it is created, in the thread and context that logged it. A
# record factory rather than a handler filter: tests' caplog records carry it too.
_base_factory = logging.getLogRecordFactory()


def _record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
    record = _base_factory(*args, **kwargs)
    record.ctx = current()
    return record


logging.setLogRecordFactory(_record_factory)


# --- trace records -------------------------------------------------------------------------


def event(logger: logging.Logger, name: str, **fields: Any) -> None:
    """Log one trace record: `name` plus fields (None values dropped). INFO level."""
    data = {k: v for k, v in fields.items() if v is not None}
    text = " ".join(f"{k}={v}" for k, v in data.items())
    logger.info("%s %s", name, text, extra={"event": name, "data": data})


def timer() -> Callable[[], int]:
    """Start a timer; calling the result gives elapsed milliseconds."""
    start = time.perf_counter()
    return lambda: round((time.perf_counter() - start) * 1000)


def truncate(text: str, n: int = TRACE_TEXT_CHARS) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def message_text_enabled() -> bool:
    """`LOG_MESSAGE_TEXT`: log users' and the model's text (truncated). On unless 0/false/no."""
    return os.environ.get("LOG_MESSAGE_TEXT", "1").strip().lower() not in {"0", "false", "no"}


# --- formatting and setup ------------------------------------------------------------------


class JsonFormatter(logging.Formatter):
    """One JSON object per record. Only known fields: never `record.__dict__` (NFR-1)."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        out.update(getattr(record, "ctx", {}))
        name = getattr(record, "event", None)
        if name is not None:
            out["event"] = name
            data = getattr(record, "data", {})
            out.update({k: v for k, v in data.items() if k not in out})
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        if record.stack_info:
            out["stack"] = self.formatStack(record.stack_info)
        return json.dumps(out, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """Human-readable stderr lines, with the context fields at the end."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        ctx = {k: v for k, v in getattr(record, "ctx", {}).items() if k != "transport"}
        if not ctx:
            return line
        first, sep, rest = line.partition("\n")  # keep tracebacks below the context
        return first + " [" + " ".join(f"{k}={v}" for k, v in ctx.items()) + "]" + sep + rest


def log_path(name: str) -> str:
    """A log file next to the code; `AGENT_LOG_FILE` overrides (e.g. a writable path in Docker)."""
    return os.environ.get("AGENT_LOG_FILE") or str(ROOT / name)


def setup_logging(
    transport: str, *, file: str | None = None, stderr: bool = False, level: int = logging.INFO
) -> None:
    """Configure the root logger for one process: a rotating JSON file and/or stderr."""
    global _default_transport
    _default_transport = transport
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):  # idempotent: calling it twice doesn't double lines
        root.removeHandler(handler)
    if file is not None:
        to_file = RotatingFileHandler(
            file, maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        to_file.setFormatter(JsonFormatter())
        root.addHandler(to_file)
    if stderr:
        to_stderr = logging.StreamHandler(sys.stderr)
        as_json = os.environ.get("LOG_FORMAT", "").strip().lower() == "json"
        to_stderr.setFormatter(JsonFormatter() if as_json else TextFormatter())
        root.addHandler(to_stderr)
