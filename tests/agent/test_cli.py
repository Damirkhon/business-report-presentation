"""agent/cli.py: the terminal REPL (FR-6). AC-6.1 (typing while a report runs) is manual.

No Docker, no network, no real model: the LLM is the `ScriptedLLM` from test_loop, the DB
read is stubbed at `agent.tools._query`, and `pipeline.claim_run` / `pipeline.execute_run`
are stubbed where `agent.tools` / `agent.jobs` look them up. Input comes from `io.StringIO`
(fully scripted sessions) or an `os.pipe` (when the test decides when lines and EOF arrive);
output is captured in `io.StringIO`. Every wait has a timeout so a broken test fails.
"""

import asyncio
import io
import json
import os
import threading
from collections.abc import Callable, Iterator
from datetime import date
from typing import Any

import pytest

import db
import obs
import pipeline
from agent import cli
from agent.cli import PROMPT, Terminal, main
from agent.llm import AssistantTurn, ToolCall
from reports import REPORTS
from slides import deck_url
from tests.agent.test_loop import ScriptedLLM, turn

TIMEOUT = 5.0  # seconds; only reached when something is broken
SEP = date(2025, 9, 1)  # a complete month whatever today's date is
TITLE = REPORTS["mbr"].title
GENERATE_ARGS = json.dumps({"report_type": "mbr", "month": "2025-09"})
REGENERATE_ARGS = json.dumps({"report_type": "mbr", "month": "2025-09", "regenerate": True})


# --- helpers ---------------------------------------------------------------------------


class Pipe:
    """stdin the test controls: lines arrive when written, EOF when closed."""

    def __init__(self) -> None:
        r, w = os.pipe()
        self.reader = os.fdopen(r, "r")
        self._writer = os.fdopen(w, "w")

    def send(self, line: str) -> None:
        self._writer.write(line + "\n")
        self._writer.flush()

    def eof(self) -> None:
        if not self._writer.closed:
            self._writer.close()

    def close(self) -> None:
        # Writer first: the reader thread then sees EOF and releases the reader's lock.
        self.eof()
        self.reader.close()


@pytest.fixture
def pipe() -> Iterator[Pipe]:
    p = Pipe()
    try:
        yield p
    finally:
        p.close()


def scripted(*lines: str) -> io.StringIO:
    return io.StringIO("".join(line + "\n" for line in lines))


async def wait_for_text(out: io.StringIO, text: str, count: int = 1) -> None:
    async def poll() -> None:
        while out.getvalue().count(text) < count:
            await asyncio.sleep(0.005)

    try:
        await asyncio.wait_for(poll(), TIMEOUT)
    except TimeoutError:
        raise AssertionError(f"{text!r} never appeared; output:\n{out.getvalue()}") from None


async def run_session(llm: Any, *lines: str) -> str:
    """Run `main` over a fully scripted stdin (EOF after the last line); return the output."""
    out = io.StringIO()
    term = Terminal(scripted(*lines), out)
    await asyncio.wait_for(main(llm=llm, terminal=term), TIMEOUT)
    return out.getvalue()


def tool_results(llm: ScriptedLLM) -> list[dict[str, Any]]:
    """Tool results the loop fed back to the model, from the last request it made."""
    messages = llm.requests[-1][0]
    return [json.loads(m["content"]) for m in messages if m["role"] == "tool"]


# --- Terminal --------------------------------------------------------------------------


async def test_ask_returns_lines_in_order_then_none_at_eof() -> None:
    out = io.StringIO()
    term = Terminal(scripted("first", "", "  third  "), out)

    answers = [await asyncio.wait_for(term.ask(PROMPT), TIMEOUT) for _ in range(4)]

    assert answers == ["first", "", "  third  ", None]  # newline stripped, nothing else
    assert out.getvalue() == PROMPT * 4


async def test_ask_waits_for_lines_from_a_pipe(pipe: Pipe) -> None:
    out = io.StringIO()
    term = Terminal(pipe.reader, out)

    pending = asyncio.create_task(term.ask(PROMPT))
    await wait_for_text(out, PROMPT)
    await asyncio.sleep(0.02)
    assert not pending.done()  # nothing typed yet

    pipe.send("hello")
    assert await asyncio.wait_for(pending, TIMEOUT) == "hello"

    pipe.eof()
    assert await asyncio.wait_for(term.ask(PROMPT), TIMEOUT) is None


async def test_say_writes_text_with_newline() -> None:
    out = io.StringIO()
    term = Terminal(scripted(), out)

    term.say("hello")
    term.say("world")

    assert out.getvalue() == "hello\nworld\n"


async def test_trace_shows_tool_name_and_arguments() -> None:
    out = io.StringIO()
    term = Terminal(scripted(), out)

    term.trace(ToolCall("c1", "get_report_status", {"report_type": "mbr", "month": "2025-09"}))

    assert out.getvalue() == "  → get_report_status({'report_type': 'mbr', 'month': '2025-09'})\n"


async def test_trace_shows_argument_error_when_arguments_are_unusable() -> None:
    out = io.StringIO()
    term = Terminal(scripted(), out)

    term.trace(ToolCall("c1", "generate_report", None, "arguments are not valid JSON (x)"))

    assert out.getvalue() == "  → generate_report(<arguments are not valid JSON (x)>)\n"


@pytest.mark.parametrize("answer", ["y", "Yes", " YES "])
async def test_confirm_yes(answer: str) -> None:
    out = io.StringIO()
    term = Terminal(scripted(answer), out)

    assert await asyncio.wait_for(term.confirm("Replace the deck?"), TIMEOUT) is True
    assert out.getvalue() == "  ? Replace the deck? [y/N] "


@pytest.mark.parametrize("lines", [[""], ["n"], ["no"], ["sure"], []], ids=repr)
async def test_confirm_anything_else_or_eof_is_no(lines: list[str]) -> None:
    out = io.StringIO()
    term = Terminal(scripted(*lines), out)

    assert await asyncio.wait_for(term.confirm("Replace the deck?"), TIMEOUT) is False
    assert out.getvalue() == "  ? Replace the deck? [y/N] "


async def test_eof_is_sticky_so_confirm_then_prompt_does_not_hang() -> None:
    """Ctrl-D at the [y/N] question used to consume the only EOF marker; the next
    `you>` prompt then waited forever."""
    term = Terminal(scripted(), io.StringIO())

    assert await asyncio.wait_for(term.confirm("Replace the deck?"), TIMEOUT) is False
    assert await asyncio.wait_for(term.ask(PROMPT), TIMEOUT) is None
    assert await asyncio.wait_for(term.ask(PROMPT), TIMEOUT) is None


async def test_notify_while_prompt_waits_prints_above_and_redraws_prompt(pipe: Pipe) -> None:
    out = io.StringIO()
    term = Terminal(pipe.reader, out)

    pending = asyncio.create_task(term.ask(PROMPT))
    await wait_for_text(out, PROMPT)
    await term.notify("✅ ready")

    assert out.getvalue() == f"{PROMPT}\n✅ ready\n{PROMPT}"
    pipe.send("typed")
    assert await asyncio.wait_for(pending, TIMEOUT) == "typed"


async def test_notify_without_waiting_prompt_just_prints_line(pipe: Pipe) -> None:
    out = io.StringIO()
    term = Terminal(pipe.reader, out)

    await term.notify("✅ ready")
    pipe.send("answered")
    assert await asyncio.wait_for(term.ask(PROMPT), TIMEOUT) == "answered"
    await term.notify("❌ failed")  # the prompt was answered: no redraw

    assert out.getvalue() == f"✅ ready\n{PROMPT}❌ failed\n"


# --- main: scripted sessions -----------------------------------------------------------


async def test_main_prints_banner_and_replies() -> None:
    llm = ScriptedLLM([turn("I can make monthly business reviews.")])

    output = await run_session(llm, "what reports can you make?", "quit")

    lines = output.split("\n")
    assert lines[0].startswith("slider-agent:")
    assert "quit" in lines[1] and "Ctrl-D" in lines[1]
    assert f"{PROMPT}agent> I can make monthly business reviews.\n" in output
    assert output.endswith("bye\n")
    assert llm.calls == 1
    assert llm.requests[0][0][-1] == {"role": "user", "content": "what reports can you make?"}


async def test_main_strips_input_and_ignores_blank_lines() -> None:
    llm = ScriptedLLM([turn("Hi.")])

    output = await run_session(llm, "", "   ", "  hello  ", "exit")

    assert llm.calls == 1  # the blank lines never reached the model
    assert llm.requests[0][0][-1] == {"role": "user", "content": "hello"}
    assert output.count("agent>") == 1
    assert output.count(PROMPT) == 4  # "", "   ", "hello", "exit"


@pytest.mark.parametrize(
    "lines", [["quit", "never read"], ["exit", "never read"], [" QUIT ", "never read"], []]
)
async def test_main_ends_on_quit_exit_or_eof(lines: list[str]) -> None:
    llm = ScriptedLLM()  # any call would make the turn fail ("ran out of turns")

    output = await run_session(llm, *lines)

    assert llm.calls == 0
    assert "Something went wrong" not in output
    assert output.count(PROMPT) == 1
    assert output.endswith(f"{PROMPT}bye\n")
    assert "Waiting" not in output


class FailsOnce:
    """LLM whose first call raises ValueError; later calls are delegated to a ScriptedLLM."""

    def __init__(self, then: ScriptedLLM) -> None:
        self.then = then
        self.failed = False

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AssistantTurn:
        if not self.failed:
            self.failed = True
            raise ValueError("unexpected response shape")
        return await self.then.chat(messages, tools)


async def test_main_survives_an_exception_in_a_turn(caplog: pytest.LogCaptureFixture) -> None:
    later = ScriptedLLM([turn("Fine now.")])

    output = await run_session(FailsOnce(later), "first", "second", "quit")

    assert "agent> Something went wrong (ValueError). Please try again.\n" in output
    assert "unexpected response shape" not in output  # no exception details for the user
    assert "agent> Fine now.\n" in output
    assert output.endswith("bye\n")
    # The failed turn was not committed: the next request starts clean.
    assert [m["content"] for m in later.requests[0][0][1:]] == ["second"]
    assert any(r.message == "turn failed" for r in caplog.records)


async def test_main_with_scripted_llm_that_always_raises() -> None:
    llm = ScriptedLLM(error=ValueError("boom"))

    output = await run_session(llm, "one", "two")

    assert output.count("Something went wrong (ValueError)") == 2
    assert output.endswith("bye\n")


# --- main: generate flows (stubbed DB and pipeline) ------------------------------------


class Stubs:
    def __init__(self) -> None:
        self.existing: dict[str, Any] | None = None  # what db.latest_succeeded returns
        self.claims: list[tuple[str, date, bool]] = []  # (key, month, replace)
        self.origins: list[dict[str, Any] | None] = []  # origin per claim
        self.executed: list[pipeline.Run] = []
        self.release = threading.Event()
        self.release.set()  # execute_run returns at once unless a test clears it


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch) -> Iterator[Stubs]:
    s = Stubs()

    def fake_query(fn: Callable[..., Any], *args: Any) -> Any:
        assert fn is db.latest_succeeded, f"unexpected DB read {fn!r}"
        return s.existing

    def fake_claim(
        key: str, month: date, *, replace: bool = True, origin: dict[str, Any] | None = None
    ) -> pipeline.Run:
        s.claims.append((key, month, replace))
        s.origins.append(origin)
        return pipeline.Run(
            run_id=41, report_key=key, month=month, template_id="tmpl-1", replace=replace
        )

    def fake_execute(run: pipeline.Run) -> str:
        if not s.release.wait(TIMEOUT):
            raise AssertionError("execute_run was never released")
        s.executed.append(run)
        return "deck-new"

    monkeypatch.setattr("agent.tools._query", fake_query)
    monkeypatch.setattr("agent.tools.pipeline.claim_run", fake_claim)
    monkeypatch.setattr("agent.jobs.pipeline.execute_run", fake_execute)
    try:
        yield s
    finally:
        s.release.set()  # never leave a worker thread blocked


READY = f"✅ {TITLE} for September 2025 is ready: {deck_url('deck-new')}"


async def test_generate_flow_posts_deck_link(stubs: Stubs) -> None:
    llm = ScriptedLLM(
        [
            turn(None, ("c1", "generate_report", GENERATE_ARGS)),
            turn("Started; the link will be posted here."),
        ]
    )

    output = await run_session(llm, "create a business review for September 2025", "quit")

    assert f"  → generate_report({json.loads(GENERATE_ARGS)})\n" in output
    assert "agent> Started; the link will be posted here.\n" in output
    assert tool_results(llm) == [
        {
            "report_type": "mbr",
            "month": "2025-09",
            "status": "started",
            "run_id": 41,
            "note": "Takes about a minute; the deck link is posted when it is ready.",
        }
    ]
    assert stubs.claims == [("mbr", SEP, False)]  # a plain request never replaces a deck
    assert stubs.origins == [None]  # AC-4.1: a REPL run has no origin
    assert [r.run_id for r in stubs.executed] == [41]
    assert output.count(READY) == 1
    assert output.index(READY) < output.index("bye")
    assert output.endswith("bye\n")


async def test_quit_waits_for_running_job(stubs: Stubs, pipe: Pipe) -> None:
    stubs.release.clear()  # execute_run blocks until the test says so
    llm = ScriptedLLM(
        [
            turn(None, ("c1", "generate_report", GENERATE_ARGS)),
            turn("Started."),
        ]
    )
    out = io.StringIO()
    session = asyncio.create_task(main(llm=llm, terminal=Terminal(pipe.reader, out)))
    try:
        pipe.send("create a business review for September 2025")
        await wait_for_text(out, "agent> Started.\n")
        pipe.send("quit")
        await wait_for_text(out, "Waiting for 1 report(s) to finish")
        await asyncio.sleep(0.05)
        assert not session.done()  # main is waiting for the job
        assert READY not in out.getvalue()

        stubs.release.set()
        await asyncio.wait_for(session, TIMEOUT)
    finally:
        stubs.release.set()
        if not session.done():
            session.cancel()

    output = out.getvalue()
    assert stubs.executed and stubs.executed[0].run_id == 41
    waiting = output.index("Waiting for 1 report(s)")
    assert waiting < output.index(READY) < output.index("bye")
    assert output.endswith(f"{READY}\nbye\n")  # no prompt waiting: printed as a plain line


async def test_notification_arrives_while_prompt_waits(stubs: Stubs, pipe: Pipe) -> None:
    stubs.release.clear()
    llm = ScriptedLLM(
        [
            turn(None, ("c1", "generate_report", GENERATE_ARGS)),
            turn("Started."),
        ]
    )
    out = io.StringIO()
    session = asyncio.create_task(main(llm=llm, terminal=Terminal(pipe.reader, out)))
    try:
        pipe.send("create a business review for September 2025")
        await wait_for_text(out, f"agent> Started.\n{PROMPT}")

        stubs.release.set()  # the job finishes while the prompt waits for input
        await wait_for_text(out, READY)
        assert out.getvalue().endswith(f"agent> Started.\n{PROMPT}\n{READY}\n{PROMPT}")

        pipe.send("quit")
        await asyncio.wait_for(session, TIMEOUT)
    finally:
        stubs.release.set()
        if not session.done():
            session.cancel()

    assert "Waiting" not in out.getvalue()
    assert out.getvalue().endswith("bye\n")


def regenerate_llm() -> ScriptedLLM:
    return ScriptedLLM(
        [
            turn(None, ("c1", "generate_report", REGENERATE_ARGS)),
            turn("Done."),
        ]
    )


async def test_regenerate_asks_and_yes_starts_a_run(stubs: Stubs) -> None:
    stubs.existing = {"deck_id": "deck-old", "status": "succeeded"}
    llm = regenerate_llm()

    output = await run_session(llm, "redo September 2025", "y", "quit")

    question = (
        f"  ? A {TITLE} for September 2025 already exists ({deck_url('deck-old')}). "
        "Generate a new one and move the old deck to the trash? [y/N] "
    )
    assert question in output
    assert stubs.claims == [("mbr", SEP, True)]
    assert [r.replace for r in stubs.executed] == [True]
    assert tool_results(llm)[0]["status"] == "started"
    assert READY in output
    assert llm.calls == 2  # "y" answered the harness, not the model


async def test_regenerate_asks_and_no_claims_nothing(stubs: Stubs) -> None:
    stubs.existing = {"deck_id": "deck-old", "status": "succeeded"}
    llm = regenerate_llm()

    output = await run_session(llm, "redo September 2025", "n", "quit")

    assert "Generate a new one and move the old deck to the trash? [y/N] " in output
    assert stubs.claims == []
    assert stubs.executed == []
    result = tool_results(llm)[0]
    assert result["status"] == "declined"
    assert result["deck_url"] == deck_url("deck-old")
    assert "✅" not in output
    assert llm.calls == 2


# --- run() -----------------------------------------------------------------------------


def record_setup_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    """Stub `obs.setup_logging` where cli looks it up (it would replace the root handlers and
    write a real file) and `asyncio.run`; returns the recorded setup calls."""
    seen: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        "agent.cli.obs.setup_logging", lambda *args, **kwargs: seen.append((args, kwargs))
    )
    monkeypatch.setattr(cli.asyncio, "run", lambda coro: coro.close())
    return seen


def test_run_without_database_url_exits_before_starting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr("agent.cli.obs.setup_logging", lambda *args, **kwargs: None)

    def no_asyncio(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("asyncio.run must not be reached")

    monkeypatch.setattr(cli.asyncio, "run", no_asyncio)

    with pytest.raises(SystemExit) as exc:
        cli.run()

    assert "Set DATABASE_URL first" in str(exc.value.code)


def test_run_sends_logs_to_a_file_not_the_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Background jobs log while the prompt waits; console log lines broke the chat display."""
    seen = record_setup_logging(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.delenv("AGENT_LOG_FILE", raising=False)
    monkeypatch.delenv("AGENT_LOG_DIR", raising=False)

    cli.run()

    assert seen == [(("cli",), {"file": obs.log_path("slider-agent.log")})]  # no stderr
    assert obs.log_path("slider-agent.log") == str(obs.ROOT / "slider-agent.log")
    assert cli.LOG_FILE == "slider-agent.log"


def test_agent_log_dir_moves_the_default_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    seen = record_setup_logging(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.delenv("AGENT_LOG_FILE", raising=False)
    monkeypatch.setenv("AGENT_LOG_DIR", str(tmp_path))

    cli.run()

    assert seen == [(("cli",), {"file": str(tmp_path / "slider-agent.log")})]


def test_agent_log_file_env_overrides_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = record_setup_logging(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    monkeypatch.setenv("AGENT_LOG_FILE", "/tmp/elsewhere.log")
    monkeypatch.setenv("AGENT_LOG_DIR", "/tmp/ignored-dir")

    cli.run()

    assert seen == [(("cli",), {"file": "/tmp/elsewhere.log"})]


def test_run_binds_the_cli_conversation_around_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 8 FR-2: asyncio.run's main task copies the context, so every record of the
    session (turns, tools, runs) carries conversation "cli"."""
    record_setup_logging(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused")
    inside: list[dict[str, Any]] = []

    def fake_run(coro: Any) -> None:
        inside.append(obs.current())
        coro.close()

    monkeypatch.setattr(cli.asyncio, "run", fake_run)

    cli.run()

    assert inside[0]["conversation"] == "cli"
    assert "conversation" not in obs.current()  # reset after run() returns
