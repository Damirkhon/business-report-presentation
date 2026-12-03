"""Run the eval cases against the real model: `uv run python -m evals.run [--case ID] [--n 3]`.

Each phrasing of each case runs N times, each in a fresh fake world and conversation. Prints a
pass-rate table and writes every run's details to evals/results/ (git-ignored).
"""

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent.llm import DEFAULT_MODEL, LLM, OpenAICompatLLM
from agent.loop import MODEL_UNAVAILABLE_REPLY, Conversation, run_agent
from evals.cases import CASES_FILE, Case, CaseError, load
from evals.grade import RecordedCall, grade
from evals.world import EvalWorld

log = logging.getLogger(__name__)

RESULTS_DIR = Path(__file__).with_name("results")
REASON_CHARS = 90


class ModelUnavailable(RuntimeError):
    pass


@dataclass
class RunResult:
    case: str
    say: str
    attempt: int
    passed: bool
    reasons: tuple[str, ...]
    seconds: float
    calls: list[RecordedCall]
    results: list[dict[str, Any]]  # what each tool returned, in call order
    reply: str


async def run_once(case: Case, text: str, attempt: int, llm: LLM) -> RunResult:
    world = EvalWorld(case)
    conversation = Conversation(messages=[dict(m) for m in case.history])
    start = time.perf_counter()
    with world.active():
        try:
            reply = await run_agent(conversation, text, world.ctx, llm)
        except Exception as e:  # a bug in the loop or world fails this run, not the whole eval
            log.debug("run raised", exc_info=True)
            reply = ""
            reasons: tuple[str, ...] = (f"run raised {type(e).__name__}: {e}",)
            passed = False
        else:
            if reply == MODEL_UNAVAILABLE_REPLY:
                raise ModelUnavailable
            world.transcript.reply = reply
            verdict = grade(case.expect, world.transcript)
            passed, reasons = verdict.passed, verdict.reasons
    return RunResult(
        case=case.id,
        say=text,
        attempt=attempt,
        passed=passed,
        reasons=reasons,
        seconds=round(time.perf_counter() - start, 2),
        calls=world.transcript.calls,
        results=world.transcript.results,
        reply=reply,
    )


async def run_all(cases: list[Case], llm: LLM, n: int) -> list[RunResult]:
    results = []
    for case in cases:
        for text in case.say:
            for attempt in range(1, n + 1):
                result = await run_once(case, text, attempt, llm)
                results.append(result)
                print("." if result.passed else "F", end="", file=sys.stderr, flush=True)
    print(file=sys.stderr)
    return results


def _cut(text: str, limit: int = REASON_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def table(cases: list[Case], results: list[RunResult]) -> str:
    rows = [("case", "runs", "passed", "rate", "s/run", "first failure")]
    for case in cases:
        mine = [r for r in results if r.case == case.id]
        ok = sum(r.passed for r in mine)
        failed = next((r for r in mine if not r.passed), None)
        reason = f'"{failed.say}": {failed.reasons[0]}' if failed else ""
        mean = sum(r.seconds for r in mine) / len(mine)
        rows.append(
            (case.id, str(len(mine)), str(ok), f"{ok / len(mine):.0%}", f"{mean:.1f}", _cut(reason))
        )
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    lines = []
    for i, row in enumerate(rows):
        cells = [row[0].ljust(widths[0])] + [row[j].rjust(widths[j]) for j in range(1, 5)]
        lines.append("  ".join([*cells, row[5]]).rstrip())
        if i == 0:
            lines.append("-" * len(lines[0]))
    total = len(results)
    ok = sum(r.passed for r in results)
    seconds = sum(r.seconds for r in results)
    lines.append("")
    lines.append(f"overall: {ok}/{total} = {ok / total:.0%} · {seconds / 60:.1f} min")
    return "\n".join(lines)


def _commit() -> str:
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain", "--", "agent/", "evals/"],
            check=False,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{head}+dirty" if dirty else head


def save(results: list[RunResult], model: str, n: int) -> Path:
    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = RESULTS_DIR / f"{stamp}-{re.sub(r'[^A-Za-z0-9.]+', '_', model)}.json"
    passed = sum(r.passed for r in results)
    payload = {
        "model": model,
        "commit": _commit(),  # "+dirty": uncommitted changes in agent/ or evals/
        "n": n,
        "passed": passed,
        "total": len(results),
        "runs": [asdict(r) for r in results],
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__)
    parser.add_argument("--model", help=f"Ollama model (default: AGENT_MODEL or {DEFAULT_MODEL})")
    parser.add_argument("--base-url", help="OpenAI-compatible base URL (default: AGENT_BASE_URL)")
    parser.add_argument("--n", type=int, default=3, help="runs per phrasing (default 3)")
    parser.add_argument("--case", action="append", default=[], help="run only this case id")
    args = parser.parse_args(argv)
    if args.n < 1:
        parser.error("--n must be at least 1")

    # Tool errors are expected in evals (that's what some cases test); keep stderr readable.
    logging.basicConfig(level=logging.ERROR)
    try:
        cases = load(CASES_FILE)
    except CaseError as e:
        print(f"cases file: {e}", file=sys.stderr)
        return 2
    if args.case:
        unknown = sorted(set(args.case) - {c.id for c in cases})
        if unknown:
            print(f"unknown case id(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        cases = [c for c in cases if c.id in args.case]

    model = args.model or os.environ.get("AGENT_MODEL") or DEFAULT_MODEL
    llm = OpenAICompatLLM(base_url=args.base_url, model=model)
    runs = sum(len(c.say) for c in cases) * args.n
    print(f"{len(cases)} case(s), {runs} run(s) on {model}", file=sys.stderr)
    try:
        results = asyncio.run(run_all(cases, llm, args.n))
    except ModelUnavailable:
        print(f"\n{MODEL_UNAVAILABLE_REPLY} Is Ollama running with {model}?", file=sys.stderr)
        return 1

    print(table(cases, results))
    print(f"details: {save(results, model, args.n)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
