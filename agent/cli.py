"""Terminal chat with slider-agent: `uv run python -m agent.cli`.

stdin is read by a daemon thread that feeds an asyncio.Queue. A daemon thread doesn't keep
the process alive on exit (an `asyncio.to_thread(input)` worker would hang until Enter), and
the event loop stays free to print job notifications while you type.
"""

import asyncio
import logging
import os
import sys
import threading
from typing import TextIO

import obs
from agent.jobs import JobRunner
from agent.llm import LLM, OpenAICompatLLM, ToolCall
from agent.loop import Conversation, run_agent
from agent.tools import ToolContext

log = logging.getLogger(__name__)

PROMPT = "you> "
LOG_FILE = "slider-agent.log"  # in obs.log_path's directory; AGENT_LOG_FILE overrides
YES = {"y", "yes"}


class Terminal:
    def __init__(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        self._in = stdin or sys.stdin
        self._out = stdout or sys.stdout
        self._lines: asyncio.Queue[str | None] = asyncio.Queue()
        self._loop = asyncio.get_running_loop()
        self._prompt: str | None = None  # the prompt currently waiting for input, if any
        # EOF is sticky: the reader thread sends one None and exits, so whoever takes it must
        # make every later ask() see EOF too (Ctrl-D at [y/N] used to hang the next prompt).
        self._eof = False
        threading.Thread(target=self._read, name="stdin-reader", daemon=True).start()

    def _read(self) -> None:
        """Runs in the reader thread: every line typed goes to the queue; None means EOF."""
        for line in iter(self._in.readline, ""):
            self._put(line.rstrip("\n"))
        self._put(None)

    def _put(self, line: str | None) -> None:
        try:
            self._loop.call_soon_threadsafe(self._lines.put_nowait, line)
        except RuntimeError:  # loop already closed: the program is exiting
            pass

    def _write(self, text: str) -> None:
        self._out.write(text)
        self._out.flush()

    async def ask(self, prompt: str) -> str | None:
        """Show `prompt` and wait for one line; None on end of input (Ctrl-D)."""
        self._write(prompt)
        if self._eof:
            return None
        self._prompt = prompt
        try:
            line = await self._lines.get()
        finally:
            self._prompt = None
        if line is None:
            self._eof = True
        return line

    def say(self, text: str) -> None:
        self._write(text + "\n")

    def trace(self, call: ToolCall) -> None:
        args = call.arguments if call.arguments is not None else f"<{call.arguments_error}>"
        self.say(f"  → {call.name}({args})")

    async def notify(self, text: str) -> None:
        """Job notifications can arrive while a prompt waits: print above it, then redraw it."""
        if self._prompt is not None:
            self._write(f"\n{text}\n{self._prompt}")
        else:
            self.say(text)

    async def confirm(self, question: str) -> bool:
        answer = await self.ask(f"  ? {question} [y/N] ")
        return answer is not None and answer.strip().lower() in YES


async def main(llm: LLM | None = None, terminal: Terminal | None = None) -> None:
    term = terminal or Terminal()
    jobs = JobRunner(term.notify)
    ctx = ToolContext(jobs=jobs, confirm=term.confirm)
    agent_llm = llm or OpenAICompatLLM()
    conversation = Conversation()

    term.say("slider-agent: ask for a report, e.g. 'create a business review for September'.")
    term.say(f"Type 'quit' or press Ctrl-D to exit. Logs: {log_file()}")
    while True:
        text = await term.ask(PROMPT)
        if text is None or text.strip().lower() in {"quit", "exit"}:
            break
        if not text.strip():
            continue
        try:
            reply = await run_agent(conversation, text.strip(), ctx, agent_llm, term.trace)
        except Exception as e:  # a bug in one turn shouldn't end the session
            log.exception("turn failed")
            term.say(f"agent> Something went wrong ({type(e).__name__}). Please try again.")
            continue
        term.say(f"agent> {reply}")

    if jobs.active:
        term.say(f"Waiting for {jobs.active} report(s) to finish… (Ctrl-C to leave now)")
        await jobs.wait()
    term.say("bye")


def log_file() -> str:
    # AGENT_LOG_FILE is the REPL's own override (it predates AGENT_LOG_DIR); never shared.
    return os.environ.get("AGENT_LOG_FILE") or obs.log_path(LOG_FILE)


def run() -> None:
    # Logs go to a file: background jobs log while the prompt waits, and stderr lines would
    # land in the middle of the chat. Outcomes users need arrive as notifications anyway.
    obs.setup_logging("cli", file=log_file())
    for name in ("DATABASE_URL",):
        if not os.environ.get(name):
            sys.exit(f"Set {name} first (see CLAUDE.md § Commands).")
    try:
        with obs.bind(conversation="cli"):  # asyncio.run's task copies this context
            asyncio.run(main())
    except KeyboardInterrupt:
        # A report already running in a worker thread can't be interrupted; Python finishes
        # it (and records its outcome) before the process exits. Ctrl-C again forces exit.
        print("\nbye", file=sys.stderr)


if __name__ == "__main__":
    run()
