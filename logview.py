"""Read slider-agent's JSON log files as a timeline (Phase 8).

    python -m logview                         # everything in the default log files
    python -m logview --conversation C123:1765  # one Slack thread, turn by turn
    python -m logview --run 20                # one run: the call that started it, its steps
    python -m logview --event turn --since 1h # every agent turn in the last hour
    python -m logview --follow                # like tail -f, filters still apply

Files default to the three transport logs next to this file (whichever exist); pass paths to
read others. Lines that aren't JSON are skipped and counted on stderr. Stdlib only.
"""

import argparse
import json
import re
import sys
import time
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DEFAULT_FILES = ("slider-agent.log", "slider-agent-slack.log", "slider-agent-mcp.log")
# Shown in the line's prefix (or not at all), so not repeated among the event's fields.
CONTEXT = frozenset(
    {"ts", "level", "logger", "msg", "transport", "conversation", "run_id", "event"}
    | {"report_type", "month", "exc", "stack"}
)

Record = dict[str, Any]


def parse_line(line: str) -> Record | None:
    """A record, or None for anything else: not JSON, not an object, or no usable `ts` (an
    ISO 8601 string with a timezone, which every later step relies on)."""
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("ts"), str):
        return None
    try:
        aware = datetime.fromisoformat(record["ts"]).tzinfo is not None
    except ValueError:
        return None
    return record if aware else None


def read(paths: Iterable[Path]) -> tuple[list[Record], int]:
    """All records from the files, merged in time order, and the count of unreadable lines."""
    records: list[Record] = []
    bad = 0
    for path in paths:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                record = parse_line(line)
                if record is None:
                    bad += 1
                else:
                    records.append(record)
    records.sort(key=lambda r: str(r["ts"]))  # ISO 8601 UTC sorts as text
    return records, bad


def parse_since(text: str) -> timedelta:
    m = re.fullmatch(r"(\d+)\s*([smhd])", text.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"--since wants e.g. 30s, 10m, 2h, 1d; got {text!r}")
    unit = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[m.group(2)]
    return timedelta(**{unit: int(m.group(1))})


def _ts(record: Record) -> datetime:
    return datetime.fromisoformat(str(record["ts"]))


def select(
    records: list[Record],
    *,
    run: int | None = None,
    conversation: str | None = None,
    event: str | None = None,
    since: timedelta | None = None,
    now: datetime | None = None,
) -> list[Record]:
    """Filter records. `run` also keeps the turn whose tool call started the run: the first
    `turn` record in that conversation logged after the call."""
    out = records
    if since is not None:
        cutoff = (now or datetime.now(UTC)) - since
        out = [r for r in out if _ts(r) >= cutoff]
    if conversation is not None:
        out = [r for r in out if r.get("conversation") == conversation]
    if run is not None:
        keep = [r for r in out if r.get("run_id") == run]
        starts = [r for r in keep if r.get("event") == "tool_call"]
        for call in starts:
            turn = next(
                (
                    r
                    for r in out
                    if r.get("event") == "turn"
                    and r.get("conversation") == call.get("conversation")
                    and str(r["ts"]) >= str(call["ts"])
                ),
                None,
            )
            if turn is not None and turn not in keep:
                keep.append(turn)
        keep_ids = {id(r) for r in keep}
        out = [r for r in out if id(r) in keep_ids]  # back in time order
    if event is not None:
        out = [r for r in out if r.get("event") == event]
    return out


def _value(v: Any) -> str:
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False) if (" " in v or not v) else v
    return json.dumps(v, ensure_ascii=False, default=str)


def format_record(record: Record) -> str:
    """One readable line: time, transport, conversation, run, then what happened."""
    ts = _ts(record).astimezone().strftime("%H:%M:%S.%f")[:-3]
    prefix = [ts, str(record.get("transport", "-"))]
    if "conversation" in record:
        prefix.append(str(record["conversation"]))
    if "run_id" in record:
        prefix.append(f"run={record['run_id']}")
    name = record.get("event")
    if name is not None:
        fields = " ".join(f"{k}={_value(v)}" for k, v in record.items() if k not in CONTEXT)
        body = f"{name} {fields}".rstrip()
    else:
        body = f"{record.get('level', '')} {record.get('logger', '')}: {record.get('msg', '')}"
    if record.get("level") in {"WARNING", "ERROR", "CRITICAL"} and name is not None:
        body = f"{record['level']} {body}"
    line = " ".join(prefix) + "  " + body
    if "exc" in record:
        last = str(record["exc"]).strip().splitlines()[-1:]  # the exception line itself
        line += "\n    " + (last[0] if last else "")
    return line


def default_paths() -> list[Path]:
    return [p for name in DEFAULT_FILES if (p := ROOT / name).exists()]


def read_new(path: Path, offset: int) -> tuple[list[str], int]:
    """Complete lines written after `offset`, and the offset just past the last one.

    A line still being written (no trailing newline yet) is left for the next poll, never
    consumed half-done. A shrunken file (rotated or truncated) is read from the start, and a
    file missing for a moment (between a rotation's rename and reopen) yields nothing.
    """
    try:
        if path.stat().st_size < offset:
            offset = 0
        with path.open("rb") as f:
            f.seek(offset)
            chunk = f.read()
    except FileNotFoundError:
        return [], offset
    end = chunk.rfind(b"\n") + 1  # 0 when there is no complete line yet
    lines = chunk[:end].decode("utf-8", errors="replace").splitlines()
    return lines, offset + end


def _follow(paths: list[Path], keep: Any) -> Iterator[str]:
    """New records as they arrive. Filters apply per record, so `--run` can't show the turn
    that started a run here (it is logged after the run's first records): use it without
    `--follow` for that. Lines written just before a rotation may be missed."""
    offsets = {p: p.stat().st_size if p.exists() else 0 for p in paths}
    while True:
        for path in paths:
            lines, offsets[path] = read_new(path, offsets[path])
            for line in lines:
                record = parse_line(line)
                if record is not None and keep([record]):
                    yield format_record(record)
        time.sleep(0.5)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m logview", description=__doc__.split("\n")[0])
    parser.add_argument("files", nargs="*", type=Path, help="log files (default: the three)")
    parser.add_argument("--run", type=int, help="one run, plus the turn that started it")
    parser.add_argument("--conversation", help="e.g. C0123:1765432100.000100, cli, mcp:7")
    parser.add_argument("--event", help="turn, tool_call, run_step, run_end, slack_event, …")
    parser.add_argument("--since", type=parse_since, help="e.g. 30s, 10m, 2h, 1d")
    parser.add_argument("--follow", action="store_true", help="keep printing new records")
    args = parser.parse_args(argv)

    missing = [p for p in args.files if not p.is_file()]
    for p in missing:
        print(f"no such log file: {p}", file=sys.stderr)
    paths = [p for p in args.files if p.is_file()] if args.files else default_paths()
    if not paths:
        if not args.files:
            print(f"no log files found in {ROOT}", file=sys.stderr)
        return 1

    def keep(records: list[Record]) -> list[Record]:
        return select(
            records, run=args.run, conversation=args.conversation, event=args.event,
            since=args.since,
        )  # fmt: skip

    records, bad = read(paths)
    for record in keep(records):
        print(format_record(record))
    if bad:
        print(f"({bad} line(s) were not JSON records and were skipped)", file=sys.stderr)
    if args.follow:
        try:
            for line in _follow(paths, keep):
                print(line, flush=True)
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
