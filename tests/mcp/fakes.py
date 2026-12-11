"""Shared fakes and helpers for the MCP server tests.

The client is opened inside each test (`connect`), not in a yielding fixture: its anyio cancel
scope must be entered and exited in the same task, and pytest-asyncio tears fixtures down in
another task.
"""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any, Literal

from mcp import Client
from mcp.client.session import ElicitationFnT

import db
import mcp_server
import pipeline
from agent.tools import JobSubmitter

TODAY = date(2026, 12, 2)
SEP = date(2026, 9, 1)
FINISHED = datetime(2026, 10, 1, 9, 1, 30, tzinfo=UTC)
EXISTING = {"id": 3, "deck_id": "old-deck", "finished_at": FINISHED}

Mode = Literal["legacy", "auto"]
ERAS: dict[Mode, str] = {"legacy": "2025-11-25", "auto": "2026-07-28"}


class FakeJobs:
    def __init__(self) -> None:
        self.submitted: list[pipeline.Run] = []

    def submit(self, run: pipeline.Run) -> None:
        self.submitted.append(run)


class FakeDB:
    """Replaces `agent.tools._query`: dispatches on the db function it is handed."""

    def __init__(
        self,
        latest_run: dict[str, Any] | None = None,
        latest_succeeded: dict[str, Any] | None = None,
    ) -> None:
        self.results: dict[Callable[..., Any], Any] = {
            db.latest_run: latest_run,
            db.latest_succeeded: latest_succeeded,
            db.recent_runs: [],
        }
        self.calls: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []

    def __call__(self, fn: Callable[..., Any], *args: Any) -> Any:
        self.calls.append((fn, args))
        if fn not in self.results:
            raise AssertionError(f"unexpected db call {fn!r}")
        return self.results[fn]


class FakeClaim:
    def __init__(self) -> None:
        self.calls: list[tuple[str, date, bool]] = []  # (key, month, replace)
        self.origins: list[dict[str, Any] | None] = []  # one per call, same order

    def __call__(
        self,
        key: str,
        month: date,
        *,
        replace: bool = True,
        origin: dict[str, Any] | None = None,
    ) -> pipeline.Run:
        self.calls.append((key, month, replace))
        self.origins.append(origin)
        return pipeline.Run(
            run_id=42, report_key=key, month=month, template_id="tmpl", replace=replace
        )


@asynccontextmanager
async def connect(
    mode: Mode,
    jobs: JobSubmitter,
    *,
    confirm: bool = False,
    elicitation_callback: ElicitationFnT | None = None,
) -> AsyncIterator[Client]:
    """A client connected in `mode`; asserts the era was really negotiated. `confirm` wires
    `mcp_server.make_confirm` into the server."""
    server = mcp_server.build_server(
        jobs, today=lambda: TODAY, make_confirm=mcp_server.make_confirm if confirm else None
    )
    async with Client(server, mode=mode, elicitation_callback=elicitation_callback) as c:
        assert c.protocol_version == ERAS[mode]
        yield c


async def call(mode: Mode, name: str, arguments: dict[str, Any], jobs: JobSubmitter) -> Any:
    async with connect(mode, jobs) as c:
        return await c.call_tool(name, arguments)


def payload(result: Any) -> dict[str, Any]:
    """The single text block of a tool result, parsed."""
    assert len(result.content) == 1
    block = result.content[0]
    assert block.type == "text"
    data = json.loads(block.text)
    assert isinstance(data, dict)
    return data
