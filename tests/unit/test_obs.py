"""obs.py: context fields, trace records, JSON/text formatting and logging setup (Phase 8,
docs/features/observability/SPEC.md FR-1, FR-2, FR-7, NFR-1).

No I/O beyond `tmp_path`. Records are inspected through `caplog` (every record carries
`record.ctx`, set by obs's record factory) and `obs.JsonFormatter`. Tests that call
`setup_logging` use the `restore_logging` fixture so caplog keeps working afterwards.
"""

import asyncio
import json
import logging
import logging.handlers
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import obs

log = logging.getLogger("tests.obs")


def ctx_of(record: logging.LogRecord) -> dict[str, Any]:
    """The context fields obs's record factory put on `record`."""
    value: dict[str, Any] = getattr(record, "ctx")  # noqa: B009 - set dynamically by obs
    return value


def data_of(record: logging.LogRecord) -> dict[str, Any]:
    """A trace record's fields (`obs.event`)."""
    value: dict[str, Any] = getattr(record, "data")  # noqa: B009 - set dynamically by obs
    return value


@pytest.fixture(autouse=True)
def capture_info(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def ours(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == log.name]


def as_json(record: logging.LogRecord) -> dict[str, Any]:
    data = json.loads(obs.JsonFormatter().format(record))
    assert isinstance(data, dict)
    return data


# --- JsonFormatter (FR-1, AC-1.1, NFR-1) -------------------------------------------------


def test_json_record_has_the_base_keys_and_context(caplog: pytest.LogCaptureFixture) -> None:
    with obs.bind(transport="slack", conversation="C1:1.0"):
        log.info("hello %s", "world")

    (record,) = ours(caplog)
    data = as_json(record)
    assert data["level"] == "INFO"
    assert data["logger"] == "tests.obs"
    assert data["msg"] == "hello world"
    assert data["transport"] == "slack"
    assert data["conversation"] == "C1:1.0"
    assert data["ts"].endswith("+00:00")  # ISO 8601 UTC
    assert "event" not in data
    assert "exc" not in data


def test_json_round_trip_with_exception_and_non_ascii(caplog: pytest.LogCaptureFixture) -> None:
    """AC-1.1: a traceback and non-ASCII text still make one parseable line."""
    try:
        raise ValueError("Ошибка: «месяц» — 2026 ✓")
    except ValueError:
        log.exception("сбой %s", "отчёта")

    (record,) = ours(caplog)
    line = obs.JsonFormatter().format(record)
    assert "\n" not in line  # one record, one line
    data = json.loads(line)
    assert data["msg"] == "сбой отчёта"
    assert data["level"] == "ERROR"
    assert "Traceback" in data["exc"]
    assert "ValueError: Ошибка: «месяц» — 2026 ✓" in data["exc"]
    assert "Ошибка" in line  # ensure_ascii=False: readable, not \u escapes


def test_event_record_carries_its_fields(caplog: pytest.LogCaptureFixture) -> None:
    with obs.bind(run_id=20):
        obs.event(log, "run_step", step="build", ms=12, deck_id=None)

    (record,) = ours(caplog)
    assert record.levelno == logging.INFO
    assert getattr(record, "event", None) == "run_step"
    assert data_of(record) == {"step": "build", "ms": 12}  # None values dropped
    data = as_json(record)
    assert data["event"] == "run_step"
    assert (data["step"], data["ms"], data["run_id"]) == ("build", 12, 20)
    assert "deck_id" not in data


def test_event_fields_do_not_override_base_or_context_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with obs.bind(conversation="real"):
        obs.event(log, "x", conversation="forged", level="DEBUG", tools=["a"])

    data = as_json(ours(caplog)[0])
    assert data["conversation"] == "real"
    assert data["level"] == "INFO"
    assert data["tools"] == ["a"]


def test_only_known_fields_reach_json(caplog: pytest.LogCaptureFixture) -> None:
    """NFR-1: arbitrary `extra` attributes are never dumped; only `data` of an event is."""
    log.info("plain", extra={"secret": "s3cr3t-token"})
    obs.event(log, "e", ok=1)
    log.info("sneaky", extra={"event": "e2", "data": {"fine": 1}, "password": "hunter2"})

    lines = [obs.JsonFormatter().format(r) for r in ours(caplog)]
    assert all("s3cr3t-token" not in line and "hunter2" not in line for line in lines)
    assert "secret" not in json.loads(lines[0])
    assert json.loads(lines[2])["fine"] == 1


def test_json_stringifies_values_json_cannot(caplog: pytest.LogCaptureFixture) -> None:
    obs.event(log, "e", when=Path("/x/y"))
    assert as_json(ours(caplog)[0])["when"] == "/x/y"


# --- bind / current (FR-2, AC-2.2) -------------------------------------------------------


def test_bind_nests_and_restores() -> None:
    assert "conversation" not in obs.current()
    with obs.bind(transport="slack", conversation="outer"):
        with obs.bind(conversation="inner", run_id=3):
            assert obs.current() == {"transport": "slack", "conversation": "inner", "run_id": 3}
        assert obs.current() == {"transport": "slack", "conversation": "outer"}
    assert "conversation" not in obs.current()
    assert "run_id" not in obs.current()


def test_bind_restores_on_error() -> None:
    with pytest.raises(RuntimeError), obs.bind(run_id=9):
        raise RuntimeError
    assert "run_id" not in obs.current()


def test_bind_rejects_unknown_fields() -> None:
    with pytest.raises(ValueError, match="secret"), obs.bind(run_id=1, secret="x"):
        pass
    assert "run_id" not in obs.current()  # nothing was set


def test_records_after_scope_have_no_fields(caplog: pytest.LogCaptureFixture) -> None:
    with obs.bind(conversation="c1", run_id=5):
        log.info("inside")
    log.info("outside")

    inside, outside = ours(caplog)
    assert ctx_of(inside) == {"conversation": "c1", "run_id": 5} | _transport()
    assert "conversation" not in ctx_of(outside)
    assert "run_id" not in ctx_of(outside)


def _transport() -> dict[str, Any]:
    """The default transport, if an earlier setup_logging in this process left one."""
    return {"transport": obs._default_transport} if obs._default_transport else {}


def test_default_transport_fills_in_when_none_is_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(obs, "_default_transport", "batch")
    assert obs.current() == {"transport": "batch"}
    with obs.bind(transport="slack"):
        assert obs.current()["transport"] == "slack"


# --- propagation into threads and tasks (AC-2.1, AC-2.2) ---------------------------------


async def test_fields_reach_records_in_to_thread(caplog: pytest.LogCaptureFixture) -> None:
    def work() -> None:
        log.info("in a worker thread")

    with obs.bind(transport="slack", conversation="C1:1.0", run_id=7):
        await asyncio.to_thread(work)
    await asyncio.to_thread(work)

    inside, after = ours(caplog)
    assert ctx_of(inside)["conversation"] == "C1:1.0"
    assert ctx_of(inside)["run_id"] == 7
    assert ctx_of(inside)["transport"] == "slack"
    assert "conversation" not in ctx_of(after)


async def test_task_created_in_scope_keeps_fields_after_scope_ends(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A background job outlives the turn that started it and still carries its fields."""
    started = asyncio.Event()
    go_on = asyncio.Event()

    async def job() -> None:
        started.set()
        await go_on.wait()
        log.info("job done")

    with obs.bind(conversation="C1:1.0"):
        task = asyncio.create_task(job())
        await started.wait()
    log.info("turn over")
    go_on.set()
    await task

    turn_over, job_done = ours(caplog)
    assert turn_over.getMessage() == "turn over"
    assert "conversation" not in ctx_of(turn_over)
    assert ctx_of(job_done)["conversation"] == "C1:1.0"


async def test_concurrent_tasks_do_not_mix_fields(caplog: pytest.LogCaptureFixture) -> None:
    async def conversation(name: str) -> None:
        with obs.bind(conversation=name):
            for i in range(5):
                await asyncio.sleep(0)  # interleave with the other task
                log.info("%s step %d", name, i)
                await asyncio.to_thread(log.info, "%s thread %d", name, i)

    await asyncio.gather(conversation("A:1"), conversation("B:2"))

    records = ours(caplog)
    assert len(records) == 20
    for r in records:
        assert ctx_of(r)["conversation"] == r.getMessage().split()[0]
    assert "conversation" not in obs.current()


# --- event / timer / truncate / message_text_enabled ------------------------------------


def test_timer_returns_elapsed_milliseconds() -> None:
    elapsed = obs.timer()
    time.sleep(0.02)
    first = elapsed()
    assert isinstance(first, int)
    assert 15 <= first < 2000
    assert elapsed() >= first


def test_truncate() -> None:
    assert obs.truncate("short") == "short"
    exact = "x" * obs.TRACE_TEXT_CHARS
    assert obs.truncate(exact) == exact
    long = "y" * (obs.TRACE_TEXT_CHARS + 1)
    cut = obs.truncate(long)
    assert len(cut) == obs.TRACE_TEXT_CHARS
    assert cut.endswith("…")
    assert obs.truncate("abcdef", 4) == "abc…"
    assert obs.truncate("", 4) == ""


@pytest.mark.parametrize(
    ("value", "enabled"),
    [
        (None, True),
        ("1", True),
        ("true", True),
        ("yes", True),
        ("", True),
        ("0", False),
        ("false", False),
        ("FALSE", False),
        (" no ", False),
        ("No", False),
    ],
)
def test_message_text_enabled(
    monkeypatch: pytest.MonkeyPatch, value: str | None, enabled: bool
) -> None:
    if value is None:
        monkeypatch.delenv("LOG_MESSAGE_TEXT", raising=False)
    else:
        monkeypatch.setenv("LOG_MESSAGE_TEXT", value)
    assert obs.message_text_enabled() is enabled


# --- TextFormatter (AC-1.2) --------------------------------------------------------------


def test_text_formatter_appends_context_without_transport(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with obs.bind(transport="slack", conversation="C1:1.0", run_id=4):
        log.info("hello")

    line = obs.TextFormatter().format(ours(caplog)[0])
    assert "[INFO] tests.obs: hello [conversation=C1:1.0 run_id=4]" in line
    assert "transport=" not in line
    assert "\n" not in line


def test_text_formatter_without_context_is_plain(caplog: pytest.LogCaptureFixture) -> None:
    log.info("hello")
    line = obs.TextFormatter().format(ours(caplog)[0])
    assert line.endswith("[INFO] tests.obs: hello")


def test_text_formatter_keeps_traceback_below_context(caplog: pytest.LogCaptureFixture) -> None:
    with obs.bind(run_id=4):
        try:
            raise KeyError("k")
        except KeyError:
            log.exception("failed")

    lines = obs.TextFormatter().format(ours(caplog)[0]).splitlines()
    assert lines[0].endswith("failed [run_id=4]")
    assert lines[1].startswith("Traceback")
    assert lines[-1] == "KeyError: 'k'"


# --- setup_logging / log_path (FR-7, AC-1.2) ---------------------------------------------


@pytest.fixture
def isolated(restore_logging: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOG_FORMAT", raising=False)


def _close_root_handlers() -> None:
    for handler in logging.getLogger().handlers:
        handler.flush()


def test_setup_logging_writes_json_lines_to_the_file(isolated: None, tmp_path: Path) -> None:
    path = tmp_path / "agent.log"
    obs.setup_logging("cli", file=str(path))
    other = logging.getLogger("tests.obs.file")

    other.info("plain ✓")
    with obs.bind(conversation="cli", run_id=3):
        obs.event(other, "run_end", status="succeeded", deck_id="d1")
        try:
            1 / 0  # noqa: B018
        except ZeroDivisionError:
            other.exception("boom")
    other.debug("below INFO: dropped")
    _close_root_handlers()

    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [r["msg"].split()[0] for r in rows] == ["plain", "run_end", "boom"]
    assert all(r["transport"] == "cli" for r in rows)  # the process-wide default
    assert rows[0]["msg"] == "plain ✓"
    assert rows[1]["event"] == "run_end"
    assert (rows[1]["status"], rows[1]["deck_id"], rows[1]["run_id"]) == ("succeeded", "d1", 3)
    assert "ZeroDivisionError" in rows[2]["exc"]
    assert obs._default_transport == "cli"


def test_setup_logging_is_idempotent(isolated: None, tmp_path: Path) -> None:
    path = tmp_path / "agent.log"
    obs.setup_logging("mcp", file=str(path))
    obs.setup_logging("mcp", file=str(path))

    root = logging.getLogger()
    assert len(root.handlers) == 1
    logging.getLogger("tests.obs.idem").warning("once")
    _close_root_handlers()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_setup_logging_without_file_or_stderr_has_no_handlers(isolated: None) -> None:
    obs.setup_logging("batch")
    assert logging.getLogger().handlers == []
    assert obs._default_transport == "batch"


def test_stderr_is_text_by_default(isolated: None, tmp_path: Path) -> None:
    obs.setup_logging("slack", file=str(tmp_path / "s.log"), stderr=True)

    handlers = logging.getLogger().handlers
    assert len(handlers) == 2
    [to_stderr] = [h for h in handlers if type(h) is logging.StreamHandler]
    assert to_stderr.stream is sys.stderr
    assert isinstance(to_stderr.formatter, obs.TextFormatter)
    [to_file] = [h for h in handlers if h is not to_stderr]
    assert isinstance(to_file, logging.handlers.RotatingFileHandler)
    assert to_file.maxBytes == 10 * 1024 * 1024
    assert to_file.backupCount == 3
    assert isinstance(to_file.formatter, obs.JsonFormatter)


@pytest.mark.parametrize("value", ["json", " JSON "])
def test_log_format_json_switches_stderr_to_json(
    isolated: None, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("LOG_FORMAT", value)
    obs.setup_logging("batch", stderr=True)

    [handler] = logging.getLogger().handlers
    assert isinstance(handler.formatter, obs.JsonFormatter)


def test_log_path_defaults_next_to_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_LOG_FILE", raising=False)
    path = obs.log_path("slider-agent-slack.log")
    assert path == str(obs.ROOT / "slider-agent-slack.log")
    assert Path(path).is_absolute()


@pytest.mark.parametrize("override", ["", None])
def test_log_path_ignores_an_empty_override(
    monkeypatch: pytest.MonkeyPatch, override: str | None
) -> None:
    if override is None:
        monkeypatch.delenv("AGENT_LOG_FILE", raising=False)
    else:
        monkeypatch.setenv("AGENT_LOG_FILE", override)
    assert obs.log_path("x.log") == str(obs.ROOT / "x.log")


def test_log_path_honours_agent_log_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_LOG_FILE", "/var/log/slider.log")
    assert obs.log_path("slider-agent-slack.log") == "/var/log/slider.log"
