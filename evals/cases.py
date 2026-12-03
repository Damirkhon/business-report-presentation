"""Eval cases: loaded from `evals/cases.toml` and validated before any model call."""

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent.tools import HANDLERS
from reports import REPORTS

CASES_FILE = Path(__file__).with_name("cases.toml")
_MONTH = re.compile(r"^\d{4}-\d{2}$")


class CaseError(ValueError):
    """The cases file is malformed; the message names the case and the problem."""


@dataclass(frozen=True)
class CallSpec:
    """A tool call to look for: the name, plus a subset of arguments that must match."""

    name: str
    args: Mapping[str, Any] = field(default_factory=dict)
    first: bool = False  # must be the first call of the turn


@dataclass(frozen=True)
class Expect:
    call: CallSpec | None = None
    call_any: tuple[CallSpec, ...] = ()  # at least one of these (several fair routes)
    no_call: tuple[CallSpec, ...] = ()
    max_calls: Mapping[str, int] = field(default_factory=dict)
    asks: bool = False  # the reply asks a question and nothing was generated
    reply_has: tuple[str, ...] = ()  # case-insensitive regexes
    reply_lacks: tuple[str, ...] = ()


@dataclass(frozen=True)
class World:
    """Fake state behind the tools, per report type: {"mbr": ("2026-09",)}, months YYYY-MM."""

    decks: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # finished decks
    running: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # runs in progress

    def has_deck(self, report_type: str, month: str) -> bool:
        return month in self.decks.get(report_type, ())

    def is_running(self, report_type: str, month: str) -> bool:
        return month in self.running.get(report_type, ())


@dataclass(frozen=True)
class Case:
    id: str
    say: tuple[str, ...]  # phrasings of the same request
    expect: Expect
    history: tuple[Mapping[str, str], ...] = ()
    world: World = World()
    confirm: bool = True  # the human's answer if the harness asks [y/N]


# --- loading ---------------------------------------------------------------------------


def load(path: Path = CASES_FILE) -> list[Case]:
    with path.open("rb") as f:
        data = tomllib.load(f)
    _keys("cases file", data, {"case"})
    raw_cases = data.get("case", [])
    if not raw_cases:
        raise CaseError(f"{path}: no [[case]] entries")

    cases: list[Case] = []
    seen: set[str] = set()
    for i, raw in enumerate(raw_cases, 1):
        case = _case(raw, f"case #{i}")
        if case.id in seen:
            raise CaseError(f"case {case.id!r}: duplicate id")
        seen.add(case.id)
        cases.append(case)
    return cases


def _keys(where: str, raw: Mapping[str, Any], allowed: set[str]) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise CaseError(f"{where}: unknown key(s) {', '.join(unknown)}")


def _strings(where: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise CaseError(f"{where}: must be a list of non-empty strings")
    return tuple(value)


def _case(raw: Mapping[str, Any], where: str) -> Case:
    case_id = raw.get("id")
    if not isinstance(case_id, str) or not case_id:
        raise CaseError(f"{where}: missing id")
    where = f"case {case_id!r}"
    _keys(where, raw, {"id", "say", "expect", "history", "world", "confirm"})

    say = _strings(f"{where}: say", raw.get("say"))
    if not say:
        raise CaseError(f"{where}: say is empty")
    if "expect" not in raw:
        raise CaseError(f"{where}: missing expect")
    confirm = raw.get("confirm", True)
    if not isinstance(confirm, bool):
        raise CaseError(f"{where}: confirm must be true or false")

    return Case(
        id=case_id,
        say=say,
        expect=_expect(raw["expect"], where),
        history=_history(raw.get("history", []), where),
        world=_world(raw.get("world", {}), where),
        confirm=confirm,
    )


def _history(raw: object, where: str) -> tuple[Mapping[str, str], ...]:
    if not isinstance(raw, list):
        raise CaseError(f"{where}: history must be a list of {{role, content}}")
    messages = []
    for m in raw:
        if not isinstance(m, dict):
            raise CaseError(f"{where}: history entries must be tables")
        _keys(f"{where}: history", m, {"role", "content"})
        if m.get("role") not in ("user", "assistant") or not isinstance(m.get("content"), str):
            raise CaseError(f"{where}: history needs role user|assistant and content text")
        messages.append({"role": m["role"], "content": m["content"]})
    return tuple(messages)


def _world(raw: object, where: str) -> World:
    if not isinstance(raw, dict):
        raise CaseError(f"{where}: world must be a table")
    _keys(f"{where}: world", raw, {"decks", "running"})
    parsed: dict[str, dict[str, tuple[str, ...]]] = {}
    for key in ("decks", "running"):
        table = raw.get(key, {})
        if not isinstance(table, dict):
            raise CaseError(f"{where}: world.{key} must be a table of report type = [months]")
        unknown = sorted(set(table) - set(REPORTS))
        if unknown:
            raise CaseError(f"{where}: world.{key} has unknown report type(s) {unknown}")
        parsed[key] = {}
        for report_type, months in table.items():
            values = _strings(f"{where}: world.{key}.{report_type}", months)
            bad = [v for v in values if not _MONTH.match(v)]
            if bad:
                raise CaseError(f"{where}: world.{key} months must be YYYY-MM, got {bad}")
            parsed[key][report_type] = values
    return World(decks=parsed["decks"], running=parsed["running"])


def _call(raw: object, where: str, *, allow_first: bool) -> CallSpec:
    if isinstance(raw, str):
        raw = {"name": raw}
    if not isinstance(raw, dict):
        raise CaseError(f"{where}: a call is a tool name or a {{name, args}} table")
    _keys(where, raw, {"name", "args", "first"} if allow_first else {"name", "args"})
    name = raw.get("name")
    if name not in HANDLERS:
        raise CaseError(f"{where}: unknown tool {name!r}; tools: {', '.join(sorted(HANDLERS))}")
    args = raw.get("args", {})
    if not isinstance(args, dict):
        raise CaseError(f"{where}: args must be a table")
    first = raw.get("first", False)
    if not isinstance(first, bool):
        raise CaseError(f"{where}: first must be true or false")
    return CallSpec(name=name, args=dict(args), first=first)


def _regexes(where: str, value: object) -> tuple[str, ...]:
    patterns = _strings(where, value)
    for p in patterns:
        try:
            re.compile(p)
        except re.error as e:
            raise CaseError(f"{where}: bad regex {p!r}: {e}") from None
    return patterns


def _expect(raw: object, where: str) -> Expect:
    if not isinstance(raw, dict) or not raw:
        raise CaseError(f"{where}: expect must be a non-empty table")
    where = f"{where}: expect"
    _keys(
        where,
        raw,
        {"call", "call_any", "no_call", "max_calls", "asks", "reply_has", "reply_lacks"},
    )

    call = _call(raw["call"], f"{where}.call", allow_first=True) if "call" in raw else None
    call_any_raw = raw.get("call_any", [])
    if not isinstance(call_any_raw, list) or ("call_any" in raw and len(call_any_raw) < 2):
        raise CaseError(f"{where}.call_any: must list two or more calls (one is just `call`)")
    call_any = tuple(_call(c, f"{where}.call_any", allow_first=False) for c in call_any_raw)
    no_call_raw = raw.get("no_call", [])
    if not isinstance(no_call_raw, list):
        raise CaseError(f"{where}.no_call: must be a list")
    no_call = tuple(_call(c, f"{where}.no_call", allow_first=False) for c in no_call_raw)

    max_calls = raw.get("max_calls", {})
    if not isinstance(max_calls, dict) or not all(
        name in HANDLERS and isinstance(n, int) and not isinstance(n, bool) and n >= 0
        for name, n in max_calls.items()
    ):
        raise CaseError(f"{where}.max_calls: must map tool names to counts >= 0")

    asks = raw.get("asks", False)
    if not isinstance(asks, bool):
        raise CaseError(f"{where}.asks: must be true or false")

    return Expect(
        call=call,
        call_any=call_any,
        no_call=no_call,
        max_calls=dict(max_calls),
        asks=asks,
        reply_has=_regexes(f"{where}.reply_has", raw.get("reply_has", [])),
        reply_lacks=_regexes(f"{where}.reply_lacks", raw.get("reply_lacks", [])),
    )
