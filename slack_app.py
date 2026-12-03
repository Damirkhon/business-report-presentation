"""slider-agent in Slack: `uv run python slack_app.py` (Socket Mode, no public URL needed).

Mentions in allow-listed channels are answered in the thread; direct messages anywhere in the
DM. Each thread or DM is its own conversation, kept in memory for an hour of idleness.

Concurrency (spec FR-5): one lock per conversation, so its messages are handled in order and
none of them is lost; one lock around model calls (`SerializedLLM`), so Ollama serves one
request at a time while turns from different conversations interleave between steps.
"""

import asyncio
import logging
import os
import re
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import pipeline
from agent.jobs import JobRunner, Notify
from agent.llm import LLM, OpenAICompatLLM, SerializedLLM, ToolCall
from agent.loop import Conversation, run_agent
from agent.tools import ToolContext

log = logging.getLogger(__name__)

CONVERSATION_TTL = 60 * 60  # seconds idle before a conversation is forgotten
SEEN_EVENTS_TTL = 10 * 60  # Slack retries arrive within minutes
RATE_LIMIT, RATE_WINDOW = 10, 5 * 60  # messages per user per window (seconds)
REACTION = "eyes"

EMPTY_HINT = "Ask me for a report, e.g. “create an operations review for September”."
NOT_ENABLED = "I'm not enabled in this channel. Send me a direct message instead."
RATE_LIMITED = "You're sending messages faster than I can handle. Please wait a few minutes."
FAILED = "Something went wrong ({}). Please try again."

Clock = Callable[[], float]
Confirm = Callable[[str], Awaitable[bool]]
Key = tuple[str, ...]


class SlackClient(Protocol):
    """The part of `slack_sdk`'s `AsyncWebClient` this module uses (tests pass a fake)."""

    async def chat_postMessage(
        self, *, channel: str, text: str | None = None, thread_ts: str | None = None
    ) -> Any: ...

    async def reactions_add(self, *, channel: str, name: str, timestamp: str) -> Any: ...


# --- pure helpers ----------------------------------------------------------------------


def strip_mention(text: str, bot_user_id: str) -> str:
    """Drop mentions of the bot (`<@U123>` or `<@U123|name>`) and collapse whitespace."""
    without = re.sub(rf"<@{re.escape(bot_user_id)}(\|[^>]*)?>", " ", text)
    return " ".join(without.split())


def is_dm(event: dict[str, Any]) -> bool:
    return event.get("channel_type") == "im"


def conversation_key(event: dict[str, Any]) -> Key:
    """Channel: one conversation per thread (a top-level mention starts one). DM: the whole
    DM, unless the message is in a thread."""
    channel = event["channel"]
    if is_dm(event):
        thread = event.get("thread_ts")
        return (channel, thread) if thread else (channel,)
    return (channel, event.get("thread_ts") or event["ts"])


def reply_thread(event: dict[str, Any]) -> str | None:
    """Where replies go: the event's thread; top-level DMs are answered top-level."""
    if is_dm(event):
        return event.get("thread_ts")
    return event.get("thread_ts") or event["ts"]


class RateLimiter:
    """At most `limit` messages per user per `window` seconds; rejected messages don't count."""

    def __init__(
        self, limit: int = RATE_LIMIT, window: float = RATE_WINDOW, clock: Clock = time.monotonic
    ) -> None:
        self._limit, self._window, self._clock = limit, window, clock
        self._times: dict[str, deque[float]] = {}
        self._warned: set[str] = set()

    def allow(self, user: str) -> bool:
        now = self._clock()
        times = self._times.setdefault(user, deque())
        while times and now - times[0] >= self._window:
            times.popleft()
        if len(times) >= self._limit:
            return False
        times.append(now)
        self._warned.discard(user)
        return True

    def should_warn(self, user: str) -> bool:
        """True once per stretch of rejected messages, so the notice isn't spammed."""
        if user in self._warned:
            return False
        self._warned.add(user)
        return True


class SeenEvents:
    """Slack re-sends an event it thinks wasn't acknowledged; handle each `event_id` once."""

    def __init__(self, ttl: float = SEEN_EVENTS_TTL, clock: Clock = time.monotonic) -> None:
        self._ttl, self._clock = ttl, clock
        self._seen: dict[str, float] = {}

    def first_time(self, event_id: str) -> bool:
        now = self._clock()
        self._seen = {k: t for k, t in self._seen.items() if now - t < self._ttl}
        if event_id in self._seen:
            return False
        self._seen[event_id] = now
        return True


@dataclass
class Entry:
    conversation: Conversation = field(default_factory=Conversation)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = 0.0


class ConversationStore:
    """Conversations in memory, dropped after `ttl` seconds idle (checked on access)."""

    def __init__(self, ttl: float = CONVERSATION_TTL, clock: Clock = time.monotonic) -> None:
        self._ttl, self._clock = ttl, clock
        self._entries: dict[Key, Entry] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: Key) -> Entry:
        now = self._clock()
        self._entries = {
            k: e
            for k, e in self._entries.items()
            # A held lock means a turn is still running (e.g. waiting on a confirmation).
            if now - e.last_used < self._ttl or e.lock.locked()
        }
        entry = self._entries.setdefault(key, Entry())
        entry.last_used = now
        return entry

    def touch(self, entry: Entry) -> None:
        entry.last_used = self._clock()


# --- message handling ------------------------------------------------------------------


@dataclass
class ThreadJobs:
    """The shared `JobRunner`, reporting back to one conversation's thread."""

    runner: JobRunner
    notify: Notify

    def submit(self, run: pipeline.Run) -> None:
        self.runner.submit(run, self.notify)


ConfirmFactory = Callable[[SlackClient, str, str | None, str], Confirm]


async def no_confirm(question: str) -> bool:
    """Until buttons exist (task 4): never replace a deck."""
    return False


@dataclass
class Deps:
    llm: LLM  # wrap in SerializedLLM: one model call at a time
    jobs: JobRunner
    bot_user_id: str
    allowed_channels: frozenset[str]
    store: ConversationStore = field(default_factory=ConversationStore)
    limiter: RateLimiter = field(default_factory=RateLimiter)
    seen: SeenEvents = field(default_factory=SeenEvents)
    # (client, channel, thread_ts, requester) → confirm(question)
    make_confirm: ConfirmFactory = lambda client, channel, thread, user: no_confirm


async def post(client: SlackClient, channel: str, thread_ts: str | None, text: str) -> None:
    """Post a message; a Slack failure is logged, never raised into the caller."""
    try:
        await client.chat_postMessage(channel=channel, text=text, thread_ts=thread_ts)
    except Exception:
        log.exception("could not post to %s (thread %s)", channel, thread_ts)


def _trace(call: ToolCall) -> None:
    args = call.arguments if call.arguments is not None else f"<{call.arguments_error}>"
    log.info("tool call %s(%s)", call.name, args)


async def handle_message(body: dict[str, Any], client: SlackClient, deps: Deps) -> None:
    """One `app_mention` or DM `message` event, from filtering to the posted reply."""
    event: dict[str, Any] = body.get("event", {})
    if event.get("bot_id") or event.get("subtype"):  # bots (incl. ourselves), edits, joins…
        return
    event_id = body.get("event_id")
    if event_id and not deps.seen.first_time(event_id):
        return
    user, channel = event.get("user"), event.get("channel")
    if not user or not channel:
        return
    thread = reply_thread(event)

    if not is_dm(event) and channel not in deps.allowed_channels:
        await post(client, channel, thread, NOT_ENABLED)
        return
    text = strip_mention(event.get("text", ""), deps.bot_user_id)
    if not text:
        await post(client, channel, thread, EMPTY_HINT)
        return
    if not deps.limiter.allow(user):
        if deps.limiter.should_warn(user):
            await post(client, channel, thread, RATE_LIMITED)
        return

    try:
        await client.reactions_add(channel=channel, name=REACTION, timestamp=event["ts"])
    except Exception:  # cosmetic: never stop the turn for it
        log.warning("could not add reaction in %s", channel, exc_info=True)

    async def notify(message: str) -> None:
        await post(client, channel, thread, message)

    ctx = ToolContext(
        jobs=ThreadJobs(deps.jobs, notify),
        confirm=deps.make_confirm(client, channel, thread, user),
    )
    entry = deps.store.get(conversation_key(event))
    async with entry.lock:
        try:
            reply = await run_agent(entry.conversation, text, ctx, deps.llm, _trace)
        except Exception as e:  # a bug in one turn must not reach Slack as a traceback
            log.exception("turn failed in %s", conversation_key(event))
            reply = FAILED.format(type(e).__name__)
        finally:
            deps.store.touch(entry)
    await post(client, channel, thread, reply)


# --- app -------------------------------------------------------------------------------


def allowed_channels(env: Mapping[str, str]) -> frozenset[str]:
    raw = env.get("SLACK_ALLOWED_CHANNELS") or ""
    return frozenset(c.strip() for c in raw.split(",") if c.strip())


def build_app(deps: Deps, bot_token: str) -> Any:
    from slack_bolt.async_app import AsyncApp

    app = AsyncApp(token=bot_token)
    # Bolt acknowledges events before running listeners (process_before_response=False),
    # so a turn that takes a minute doesn't make Slack retry.
    tasks: set[asyncio.Task[None]] = set()

    def spawn(body: dict[str, Any], client: SlackClient) -> None:
        task = asyncio.create_task(handle_message(body, client, deps))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    @app.event("app_mention")
    async def on_mention(body: dict[str, Any], client: Any) -> None:
        spawn(body, client)

    @app.event("message")
    async def on_message(body: dict[str, Any], client: Any) -> None:
        if is_dm(body.get("event", {})):  # channel messages arrive as app_mention instead
            spawn(body, client)

    return app


async def main() -> None:
    from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler

    bot_token, app_token = os.environ["SLACK_BOT_TOKEN"], os.environ["SLACK_APP_TOKEN"]
    channels = allowed_channels(os.environ)
    llm = SerializedLLM(OpenAICompatLLM())
    jobs = JobRunner(notify=_unrouted)

    # The bot's own user id, to strip its mention from messages. Placeholder until auth_test.
    deps = Deps(llm=llm, jobs=jobs, bot_user_id="", allowed_channels=channels)
    app = build_app(deps, bot_token)
    deps.bot_user_id = (await app.client.auth_test())["user_id"]
    log.info("connected as %s; allowed channels: %s", deps.bot_user_id, sorted(channels) or "none")
    await AsyncSocketModeHandler(app, app_token).start_async()


async def _unrouted(text: str) -> None:
    # Every Slack run is submitted with its thread's notify; this only catches a bug.
    log.error("job notification with no thread: %s", text)


def run() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )
    missing = [
        n for n in ("DATABASE_URL", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN") if not os.environ.get(n)
    ]
    if missing:
        sys.exit(f"Set {', '.join(missing)} first (see CLAUDE.md § Commands).")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("bye", file=sys.stderr)


if __name__ == "__main__":
    run()
