"""logview.py: reading, filtering and printing the JSON log files (Phase 8 FR-8, AC-8.1).

Pure functions on a fixture file in `tmp_path`: two Slack conversations interleaved, run 20
started from conversation A, a background run's steps, and one malformed line.
"""

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import logview

A, B = "C1:100.0", "C2:200.0"


def rec(ts: str, **fields: Any) -> dict[str, Any]:
    return {
        "ts": f"2026-12-10T10:{ts}+00:00",
        "level": "INFO",
        "logger": "x",
        "msg": fields.pop("msg", ""),
        "transport": "slack",
        **fields,
    }


# Written out of order across two files: `read` must merge them by time.
FILE_1 = [
    rec("00:00.000", conversation=A, event="slack_event", reason="accepted", user="U1"),
    rec(
        "00:02.000",
        conversation=A,
        event="tool_call",
        tool="generate_report",
        run_id=20,
        outcome="started",
        ms=40,
    ),
    rec(
        "00:03.000",
        conversation=A,
        event="turn",
        steps=2,
        tools=["generate_report"],
        outcome="reply",
        ms=900,
    ),
    rec(
        "00:10.000",
        conversation=A,
        run_id=20,
        report_type="mbr",
        month="2026-11",
        event="run_step",
        step="build",
        ms=5000,
    ),
    rec(
        "00:20.000",
        conversation=A,
        run_id=20,
        event="run_end",
        status="succeeded",
        deck_id="d1",
        ms=15000,
    ),
]
FILE_2 = [
    rec("00:01.000", conversation=B, event="slack_event", reason="accepted", user="U2"),
    rec("00:04.000", conversation=B, event="turn", steps=1, tools=[], outcome="reply", ms=300),
    rec("00:05.000", conversation=B, msg="a plain line"),
    rec("00:30.000", conversation=A, event="turn", steps=1, tools=[], outcome="reply", ms=100),
]


# Records whose `ts` the later steps (sorting, --since) couldn't use (AC-8.1: skipped).
BAD_TS = '{"ts": 5}\n{"ts": "garbage"}\n{"ts": "2026-12-10T10:00:00", "msg": "naive"}\n'


@pytest.fixture
def files(tmp_path: Path) -> list[Path]:
    one, two = tmp_path / "slider-agent-slack.log", tmp_path / "slider-agent.log"
    one.write_text(
        "\n".join(json.dumps(r) for r in FILE_1) + "\nnot json at all\n\n" + BAD_TS,
        encoding="utf-8",
    )
    two.write_text(
        "\n".join(json.dumps(r) for r in FILE_2) + '\n[1, 2]\n{"no": "ts"}\n', encoding="utf-8"
    )
    return [one, two]


def times(records: list[dict[str, Any]]) -> list[str]:
    return [r["ts"][14:23] for r in records]  # "MM:SS.fff"


# --- parse_line / read -------------------------------------------------------------------


@pytest.mark.parametrize("line", ["oops", "[1]", '{"msg": "no ts"}', '"text"', ""])
def test_parse_line_rejects_non_records(line: str) -> None:
    assert logview.parse_line(line) is None


def test_parse_line_accepts_a_record() -> None:
    line = '{"ts": "2026-12-10T10:00:00.000+00:00", "msg": "ä"}'
    assert logview.parse_line(line) == {"ts": "2026-12-10T10:00:00.000+00:00", "msg": "ä"}


@pytest.mark.parametrize(
    "line",
    [
        '{"ts": 5}',
        '{"ts": null}',
        '{"ts": "garbage"}',
        '{"ts": "2026-12-10T10:00:00"}',  # naive: can't be compared with aware times
        '{"ts": "2026-13-40T10:00:00+00:00"}',
    ],
)
def test_parse_line_rejects_unusable_ts(line: str) -> None:
    assert logview.parse_line(line) is None


def test_read_merges_by_time_and_counts_bad_lines(files: list[Path]) -> None:
    records, bad = logview.read(files)

    # "not json at all", "[1, 2]", a dict without ts, and the three BAD_TS lines; blank
    # lines don't count
    assert bad == 6
    assert len(records) == len(FILE_1) + len(FILE_2)
    assert times(records) == sorted(times(records))
    assert times(records)[:3] == ["00:00.000", "00:01.000", "00:02.000"]


# --- select ------------------------------------------------------------------------------


def test_select_conversation_returns_only_its_records_in_order(files: list[Path]) -> None:
    records, _ = logview.read(files)

    a = logview.select(records, conversation=A)
    assert {r["conversation"] for r in a} == {A}
    assert times(a) == [
        "00:00.000",
        "00:02.000",
        "00:03.000",
        "00:10.000",
        "00:20.000",
        "00:30.000",
    ]
    b = logview.select(records, conversation=B)
    assert times(b) == ["00:01.000", "00:04.000", "00:05.000"]


def test_select_run_returns_its_records_and_the_turn_that_started_it(
    files: list[Path],
) -> None:
    records, _ = logview.read(files)

    run = logview.select(records, run=20)

    assert [r.get("event") for r in run] == ["tool_call", "turn", "run_step", "run_end"]
    turn = run[1]
    assert turn["conversation"] == A
    assert turn["tools"] == ["generate_report"]  # the first turn in A after the call, not B's
    assert times(run) == ["00:02.000", "00:03.000", "00:10.000", "00:20.000"]


def test_select_run_without_a_tool_call_returns_only_the_run(files: list[Path]) -> None:
    records, _ = logview.read(files)
    batch = [r for r in records if r.get("event") != "tool_call"]  # e.g. a main.py run

    assert [r["event"] for r in logview.select(batch, run=20)] == ["run_step", "run_end"]


def test_select_unknown_run_is_empty(files: list[Path]) -> None:
    records, _ = logview.read(files)
    assert logview.select(records, run=99) == []


def test_select_event(files: list[Path]) -> None:
    records, _ = logview.read(files)

    turns = logview.select(records, event="turn")
    assert times(turns) == ["00:03.000", "00:04.000", "00:30.000"]
    assert times(logview.select(records, event="turn", conversation=B)) == ["00:04.000"]


def test_select_since_with_fixed_now(files: list[Path]) -> None:
    records, _ = logview.read(files)
    now = datetime(2026, 12, 10, 10, 0, 30, tzinfo=UTC)

    recent = logview.select(records, since=timedelta(seconds=20), now=now)

    assert times(recent) == ["00:10.000", "00:20.000", "00:30.000"]  # cutoff is inclusive
    assert logview.select(records, since=timedelta(days=1), now=now) == records


def test_select_without_filters_returns_everything(files: list[Path]) -> None:
    records, _ = logview.read(files)
    assert logview.select(records) == records


# --- parse_since -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("30s", timedelta(seconds=30)),
        ("10m", timedelta(minutes=10)),
        ("2h", timedelta(hours=2)),
        ("1d", timedelta(days=1)),
        (" 5 m ", timedelta(minutes=5)),
    ],
)
def test_parse_since_valid(text: str, expected: timedelta) -> None:
    assert logview.parse_since(text) == expected


@pytest.mark.parametrize("text", ["", "10", "m", "1w", "-5m", "1.5h", "10 minutes"])
def test_parse_since_invalid(text: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError, match="--since"):
        logview.parse_since(text)


# --- format_record -----------------------------------------------------------------------


def local_time(ts: str) -> str:
    return datetime.fromisoformat(ts).astimezone().strftime("%H:%M:%S.%f")[:-3]


def test_format_event_record() -> None:
    record = rec(
        "00:10.000",
        conversation=A,
        run_id=20,
        report_type="mbr",
        month="2026-11",
        event="run_step",
        step="build",
        ms=5000,
        note="two words",
        tools=["a"],
    )

    line = logview.format_record(record)

    assert line == (
        f"{local_time(record['ts'])} slack {A} run=20  "
        'run_step step=build ms=5000 note="two words" tools=["a"]'
    )
    assert "report_type" not in line  # context fields aren't repeated as event fields
    assert "level" not in line


def test_format_plain_record() -> None:
    record = rec("00:05.000", conversation=B, msg="a plain line")
    record["level"] = "WARNING"

    assert logview.format_record(record) == (
        f"{local_time(record['ts'])} slack {B}  WARNING x: a plain line"
    )


def test_format_warning_event_shows_its_level() -> None:
    record = rec("00:05.000", event="tool_call", tool="t")
    record["level"] = "WARNING"
    assert logview.format_record(record).endswith("  WARNING tool_call tool=t")


def test_format_record_without_transport_or_conversation() -> None:
    record = {"ts": "2026-12-10T10:00:00+00:00", "level": "INFO", "logger": "m", "msg": "hi"}
    assert logview.format_record(record) == f"{local_time(record['ts'])} -  INFO m: hi"


def test_format_record_with_exc_shows_the_exception_line() -> None:
    record = rec(
        "00:06.000",
        msg="turn failed",
        exc='Traceback (most recent call last):\n  File "x.py", line 1\nValueError: bad\n',
    )
    record["level"] = "ERROR"

    first, second = logview.format_record(record).split("\n")
    assert first.endswith("ERROR x: turn failed")
    assert second == "    ValueError: bad"


# --- main --------------------------------------------------------------------------------


def test_main_run_prints_the_run_and_its_turn(
    files: list[Path], capsys: pytest.CaptureFixture[str]
) -> None:
    assert logview.main([*map(str, files), "--run", "20"]) == 0

    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert len(lines) == 4
    assert "tool_call" in lines[0] and "run=20" in lines[0]
    assert "turn" in lines[1] and 'tools=["generate_report"]' in lines[1]
    assert "run_step step=build" in lines[2]
    assert "run_end status=succeeded deck_id=d1" in lines[3]
    assert "6 line(s)" in err


def test_main_conversation_filter(files: list[Path], capsys: pytest.CaptureFixture[str]) -> None:
    assert logview.main([*map(str, files), "--conversation", B, "--event", "turn"]) == 0
    [line] = capsys.readouterr().out.splitlines()
    assert B in line and "turn steps=1" in line


def test_select_since_does_not_crash_on_a_file_with_bad_ts(files: list[Path]) -> None:
    """Naive or garbage timestamps used to reach the --since comparison and raise."""
    assert logview.main([*map(str, files), "--since", "1h"]) == 0


def test_main_skips_a_missing_file_and_reads_the_others(
    files: list[Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "gone.log"

    assert logview.main([str(missing), str(files[1]), "--conversation", B]) == 0

    out, err = capsys.readouterr()
    assert f"no such log file: {missing}" in err
    assert len(out.splitlines()) == 3  # conversation B, all in the second file


def test_main_with_only_missing_files_returns_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "gone.log"

    assert logview.main([str(missing)]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert f"no such log file: {missing}" in err
    assert "no log files found" not in err


# --- read_new (--follow) -----------------------------------------------------------------


def test_read_new_leaves_a_half_written_line_for_the_next_poll(tmp_path: Path) -> None:
    path = tmp_path / "a.log"
    path.write_bytes(b'{"n": 1}\n{"n": 2}\n{"n": ')

    lines, offset = logview.read_new(path, 0)
    assert lines == ['{"n": 1}', '{"n": 2}']
    assert offset == len(b'{"n": 1}\n{"n": 2}\n')

    assert logview.read_new(path, offset) == ([], offset)  # still incomplete

    with path.open("ab") as f:
        f.write('3, "s": "ä"}\n{"n": 4}\n'.encode())
    lines, offset = logview.read_new(path, offset)
    assert lines == ['{"n": 3, "s": "ä"}', '{"n": 4}']  # the partial line, whole
    assert offset == path.stat().st_size


def test_read_new_from_an_offset_returns_only_new_lines(tmp_path: Path) -> None:
    path = tmp_path / "a.log"
    path.write_text("old\n")
    start = path.stat().st_size
    with path.open("a") as f:
        f.write("new\n")

    assert logview.read_new(path, start) == (["new"], path.stat().st_size)


def test_read_new_restarts_when_the_file_shrank(tmp_path: Path) -> None:
    path = tmp_path / "a.log"
    path.write_text("one\ntwo\nthree\n")
    big = path.stat().st_size
    path.write_text("x\n")  # rotated or truncated

    assert logview.read_new(path, big) == (["x"], 2)


def test_read_new_missing_file_keeps_the_offset(tmp_path: Path) -> None:
    assert logview.read_new(tmp_path / "gone.log", 42) == ([], 42)


def test_main_with_no_files_returns_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(logview, "ROOT", tmp_path)  # no default log files there

    assert logview.main([]) == 1
    assert "no log files found" in capsys.readouterr().err


def test_default_paths_are_the_existing_transport_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(logview, "ROOT", tmp_path)
    (tmp_path / "slider-agent-mcp.log").write_text("")
    (tmp_path / "slider-agent.log").write_text("")

    assert logview.default_paths() == [
        tmp_path / "slider-agent.log",
        tmp_path / "slider-agent-mcp.log",
    ]
