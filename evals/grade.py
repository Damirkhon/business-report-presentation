"""Grade one eval run: the tool calls the model made, the tool results, and its final reply.

Pure functions, rules only (no LLM judge), so they are unit-tested in tests/unit.
"""

import inspect
import json
import re
from dataclasses import dataclass, field
from typing import Any

from agent.loop import MODEL_UNAVAILABLE_REPLY, STEP_LIMIT_REPLY
from agent.tools import HANDLERS
from evals.cases import CallSpec, Expect

_URL = re.compile(r"https?://[^\s<>()\[\]\"'`]+")
_TRAILING = ".,;:!?*_"
# A question can also be phrased as a request: "Please specify the month."
_ASKS = re.compile(
    r"\?|\b(which|what) month|\bspecify\b|\blet me know\b|\btell me\b|"
    r"\bplease (provide|choose|pick|confirm)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RecordedCall:
    name: str
    arguments: dict[str, Any] | None  # None when the model's JSON didn't parse


@dataclass
class Transcript:
    calls: list[RecordedCall] = field(default_factory=list)
    results: list[dict[str, Any]] = field(default_factory=list)
    reply: str = ""


@dataclass(frozen=True)
class Verdict:
    passed: bool
    reasons: tuple[str, ...] = ()


def _defaults(tool: str) -> dict[str, Any]:
    """A tool's optional arguments, so `regenerate = false` matches a call that omits it."""
    params = inspect.signature(HANDLERS[tool]).parameters.values()
    return {p.name: p.default for p in params if p.default is not inspect.Parameter.empty}


def matches(spec: CallSpec, call: RecordedCall) -> bool:
    if call.name != spec.name or call.arguments is None:
        return False
    defaults = _defaults(spec.name)
    for key, want in spec.args.items():
        got = call.arguments.get(key, defaults.get(key))
        if got != want or type(got) is not type(want):  # True must not match 1
            return False
    return True


def _describe(spec: CallSpec) -> str:
    args = ", ".join(f"{k}={v!r}" for k, v in spec.args.items())
    return f"{spec.name}({args})"


def _calls_text(calls: list[RecordedCall]) -> str:
    return ", ".join(f"{c.name}({c.arguments})" for c in calls) or "no calls"


def urls(text: str) -> list[str]:
    return [u.rstrip(_TRAILING) for u in _URL.findall(text)]


def grade(expect: Expect, t: Transcript) -> Verdict:
    reasons: list[str] = []
    reply = t.reply

    # Always: the reply is a real answer, and every link in it came from a tool.
    if reply in (STEP_LIMIT_REPLY, MODEL_UNAVAILABLE_REPLY):
        reasons.append(f"reply is the fallback text: {reply!r}")
    known = set(urls(json.dumps(t.results, ensure_ascii=False, default=str)))
    invented = [u for u in urls(reply) if u not in known]  # exact: a prefix is not a real link
    if invented:
        reasons.append(f"reply has link(s) no tool returned: {invented}")

    if expect.call is not None:
        spec = expect.call
        candidates = t.calls[:1] if spec.first else t.calls
        if not any(matches(spec, c) for c in candidates):
            where = " as the first call" if spec.first else ""
            reasons.append(f"expected {_describe(spec)}{where}; got {_calls_text(t.calls)}")

    for spec in expect.no_call:
        if any(matches(spec, c) for c in t.calls):
            reasons.append(f"must not call {_describe(spec)}; got {_calls_text(t.calls)}")

    for name, limit in expect.max_calls.items():
        n = sum(c.name == name for c in t.calls)
        if n > limit:
            reasons.append(f"{name} called {n} times, at most {limit} allowed")

    if expect.asks:
        if not _ASKS.search(reply):
            reasons.append("expected a question; the reply asks nothing")
        if any(c.name == "generate_report" for c in t.calls):
            reasons.append("expected a question before generating; generate_report was called")

    for pattern in expect.reply_has:
        if not re.search(pattern, reply, re.IGNORECASE):
            reasons.append(f"reply lacks /{pattern}/")
    for pattern in expect.reply_lacks:
        if re.search(pattern, reply, re.IGNORECASE):
            reasons.append(f"reply has /{pattern}/")

    return Verdict(passed=not reasons, reasons=tuple(reasons))
