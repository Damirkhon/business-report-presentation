"""What a transport keeps in Postgres across restarts (Phase 9).

Transports reach the database only through `agent/` (CLAUDE.md layering), so this is where
`slack_app.py` gets its conversation store and its list of interrupted runs. Every call runs
blocking psycopg in a worker thread.
"""

import asyncio
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import db


def _with_conn(fn: Callable[..., Any], *args: Any) -> Any:
    with db.connect() as conn:
        return fn(conn, *args)


class PgConversationRepo:
    """Conversations in `agent_conversations`, for one transport."""

    def __init__(self, transport: str) -> None:
        self.transport = transport

    async def load(self, key: str) -> list[dict[str, Any]] | None:
        result: list[dict[str, Any]] | None = await asyncio.to_thread(
            _with_conn, db.load_conversation, key
        )
        return result

    async def save(self, key: str, messages: list[dict[str, Any]]) -> None:
        await asyncio.to_thread(_with_conn, db.save_conversation, key, self.transport, messages)

    async def purge(self, older_than: timedelta) -> int:
        deleted: int = await asyncio.to_thread(_with_conn, db.purge_conversations, older_than)
        return deleted


async def interrupt_runs(transport: str) -> list[dict[str, Any]]:
    """Fail this transport's runs left `running` by a restart; returns them (with `origin`)."""
    rows: list[dict[str, Any]] = await asyncio.to_thread(_with_conn, db.interrupt_runs, transport)
    return rows
