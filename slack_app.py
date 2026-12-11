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
import secrets
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

import obs
from agent.jobs import JobRunner, Notify, report_label
from agent.llm import LLM, OpenAICompatLLM, SerializedLLM, ToolCall
from agent.loop import MAX_HISTORY, Conversation, run_agent, trim_history
from agent.persistence import PgConversationRepo, interrupt_runs
from agent.tools import ToolContext

if TYPE_CHECKING:  # the transport talks to agent/ only (CLAUDE.md layering)
    import pipeline

log = logging.getLogger(__name__)

CONVERSATION_TTL = 60 * 60  # seconds idle before a conversation leaves memory
CONVERSATION_RETENTION_DAYS = 7  # days idle before a stored conversation is deleted
PURGE_EVERY = 60 * 60  # seconds between retention purges while the bot runs
SEEN_EVENTS_TTL = 10 * 60  # Slack retries arrive within minutes
RATE_LIMIT, RATE_WINDOW = 10, 5 * 60  # messages per user per window (seconds)
REACTION = "eyes"

EMPTY_HINT = "Ask me for a report, e.g. “create an operations review for September”."
NOT_ENABLED = "I'm not enabled in this channel. Send me a direct message instead."
RATE_LIMITED = "You're sending messages faster than I can handle. Please wait a few minutes."
FAILED = "Something went wrong ({}). Please try again."

CONFIRM_TIMEOUT = 120  # seconds; no answer counts as "no" (spec FR-4)
YES_ACTION, NO_ACTION = "confirm_yes", "confirm_no"
YES_LABEL, NO_LABEL = "Yes, replace", "No, keep it"
TIMED_OUT = "No answer, kept the existing deck."
EXPIRED = "This question has expired."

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
    loaded: bool = False  # stored history restored (or there is no store)


class ConversationRepo(Protocol):
    """Where conversations persist (Phase 9). Keys are strings like `slack:C0123:1765.0001`."""

    async def load(self, key: str) -> list[dict[str, Any]] | None: ...

    async def save(self, key: str, messages: list[dict[str, Any]]) -> None: ...

    async def purge(self, older_than: timedelta) -> int: ...


def _valid_history(messages: Any) -> bool:
    """Stored history we can hand to the model: a list of messages that each have a role."""
    return isinstance(messages, list) and all(
        isinstance(m, dict) and isinstance(m.get("role"), str) for m in messages
    )


def storage_key(key: Key) -> str:
    return "slack:" + ":".join(key)


class ConversationStore:
    """Conversations in memory, dropped after `ttl` seconds idle (checked on access), backed
    by a `ConversationRepo` when given one: the first turn after a restart reloads a thread.

    Without a repo (tests, or by choice) it is memory only, as before Phase 9.
    """

    def __init__(
        self,
        repo: ConversationRepo | None = None,
        ttl: float = CONVERSATION_TTL,
        clock: Clock = time.monotonic,
    ) -> None:
        self._repo, self._ttl, self._clock = repo, ttl, clock
        self._entries: dict[Key, Entry] = {}

    async def restore(self, key: Key, entry: Entry) -> bool:
        """Load the thread's stored history into a new entry, once. Call under `entry.lock`,
        so two first messages can't load twice. Returns whether this turn may save: False if
        loading failed (DB down), so a short history never overwrites the stored one.

        Trade-off: turns answered while the load kept failing are replaced by the stored
        history once a load succeeds (the stored one is the longer, saved record)."""
        if entry.loaded or self._repo is None:
            entry.loaded = True
            return True
        try:
            messages = await self._repo.load(storage_key(key))
        except Exception:
            log.warning("could not load conversation %s; going on without it", key, exc_info=True)
            obs.event(log, "conversation_load", hit="error")
            return False  # not marked loaded: the next turn tries again
        entry.loaded = True
        if messages is None:
            obs.event(log, "conversation_load", hit="new", messages=0)
        elif _valid_history(messages):
            # Trimmed again so it starts at a user message, as the model API requires.
            entry.conversation.messages = trim_history(messages, MAX_HISTORY)
            obs.event(log, "conversation_load", hit="db", messages=len(messages))
        else:
            log.warning("stored conversation %s has an unexpected shape; ignoring it", key)
            obs.event(log, "conversation_load", hit="corrupt")
        return True

    async def save(self, key: Key, entry: Entry) -> None:
        """Persist the trimmed history; a failure is logged, never raised into the turn."""
        if self._repo is None:
            return
        try:
            await self._repo.save(
                storage_key(key), trim_history(entry.conversation.messages, MAX_HISTORY)
            )
        except Exception as e:  # noqa: BLE001 — logged, but without exc_info (see below)
            # Type only: a DB error can quote the JSON document, i.e. the user's text.
            log.warning("could not save conversation %s (%s)", key, type(e).__name__)

    async def purge(self, older_than: timedelta) -> int:
        if self._repo is None:
            return 0
        deleted = await self._repo.purge(older_than)
        obs.event(log, "conversation_purge", deleted=deleted)
        return deleted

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

    def submit(self, run: "pipeline.Run") -> None:
        self.runner.submit(run, self.notify)


class ButtonClient(Protocol):
    """What `Confirmations` needs from `AsyncWebClient`: messages with buttons, edited later."""

    async def chat_postMessage(
        self,
        *,
        channel: str,
        text: str | None = None,
        thread_ts: str | None = None,
        blocks: Sequence[dict[str, Any]] | None = None,
    ) -> Any: ...

    async def chat_update(
        self,
        *,
        channel: str,
        ts: str,
        text: str | None = None,
        blocks: Sequence[dict[str, Any]] | None = None,
    ) -> Any: ...

    async def chat_postEphemeral(
        self, *, channel: str, user: str, text: str | None = None, thread_ts: str | None = None
    ) -> Any: ...


class Answer(Enum):
    ACCEPTED = "accepted"
    NOT_REQUESTER = "not_requester"
    EXPIRED = "expired"


@dataclass
class _Pending:
    requester: str
    future: asyncio.Future[bool]


def _text_block(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def _button(label: str, action_id: str, value: str, style: str | None = None) -> dict[str, Any]:
    button: dict[str, Any] = {
        "type": "button",
        "action_id": action_id,
        "text": {"type": "plain_text", "text": label},
        "value": value,
    }
    if style:
        button["style"] = style
    return button


class Confirmations:
    """D5 in Slack: a yes/no question with buttons only the requester may press.

    `asker(...)` returns the `confirm` for one turn's `ToolContext`. Each question gets a
    one-off token carried in the buttons' `value`; the action handler resolves the waiting
    future through `answer`. The asker owns the message: it edits it once the answer is in or
    the timeout passes, so the buttons are removed exactly once.
    """

    def __init__(self, client: ButtonClient, timeout: float = CONFIRM_TIMEOUT) -> None:
        self._client = client
        self._timeout = timeout
        self._pending: dict[str, _Pending] = {}

    @property
    def pending(self) -> int:
        return len(self._pending)

    def asker(self, channel: str, thread_ts: str | None, requester: str) -> Confirm:
        async def confirm(question: str) -> bool:
            return await self.ask(channel, thread_ts, requester, question)

        return confirm

    async def ask(self, channel: str, thread_ts: str | None, requester: str, question: str) -> bool:
        token = secrets.token_urlsafe(12)
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending[token] = _Pending(requester, future)
        try:
            try:
                response = await self._client.chat_postMessage(
                    channel=channel,
                    thread_ts=thread_ts,
                    text=question,  # notification / fallback text
                    blocks=[
                        _text_block(question),
                        {
                            "type": "actions",
                            "elements": [
                                _button(YES_LABEL, YES_ACTION, token, style="danger"),
                                _button(NO_LABEL, NO_ACTION, token),
                            ],
                        },
                    ],
                )
                ts: str = response["ts"]
            except Exception:  # can't ask → the answer is no (D5: never replace unasked)
                log.exception("could not post confirmation in %s", channel)
                return False
            try:
                answer = await asyncio.wait_for(future, self._timeout)
            except TimeoutError:
                answer, outcome = False, TIMED_OUT
            else:
                outcome = f"<@{requester}> chose: {YES_LABEL if answer else NO_LABEL}."
            await self._close(channel, ts, f"{question}\n→ {outcome}")
            return answer
        finally:
            self._pending.pop(token, None)

    def answer(self, token: str, user: str, yes: bool) -> tuple[Answer, str | None]:
        """A button press. Returns the outcome and the requester (for the "only …" notice)."""
        pending = self._pending.get(token)
        if pending is None or pending.future.done():
            return Answer.EXPIRED, None
        if user != pending.requester:
            return Answer.NOT_REQUESTER, pending.requester
        del self._pending[token]
        pending.future.set_result(yes)
        return Answer.ACCEPTED, pending.requester

    async def _close(self, channel: str, ts: str, text: str) -> None:
        try:
            await self._client.chat_update(
                channel=channel, ts=ts, text=text, blocks=[_text_block(text)]
            )
        except Exception:
            log.exception("could not update confirmation %s in %s", ts, channel)


async def handle_action(
    body: dict[str, Any], client: ButtonClient, confirmations: Confirmations
) -> None:
    """A Yes/No press (Bolt has already acked it)."""
    action = (body.get("actions") or [{}])[0]
    user = body.get("user", {}).get("id", "")
    channel = body.get("channel", {}).get("id", "")
    thread_ts = body.get("message", {}).get("thread_ts")
    outcome, requester = confirmations.answer(
        action.get("value", ""), user, action.get("action_id") == YES_ACTION
    )
    if outcome is Answer.ACCEPTED or not channel or not user:
        return
    text = EXPIRED if outcome is Answer.EXPIRED else f"Only <@{requester}> can confirm this."
    try:
        await client.chat_postEphemeral(channel=channel, user=user, text=text, thread_ts=thread_ts)
    except Exception:
        log.exception("could not post ephemeral notice in %s", channel)


async def no_confirm(question: str) -> bool:
    """Without buttons (no `Confirmations` configured): never replace a deck."""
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
    confirmations: Confirmations | None = None  # None: replacing is always declined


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
    user, channel = event.get("user"), event.get("channel")
    if not user or not channel:
        return
    event_id = body.get("event_id")
    # Everything logged from here on, including the turn, its tools and any run it starts,
    # carries this conversation. Bot messages and subtypes above aren't logged: in a DM that
    # would be every reply the bot posts itself.
    with obs.bind(transport="slack", conversation=":".join(conversation_key(event))):
        if event_id and not deps.seen.first_time(event_id):  # a Slack retry of one we have
            _slack_event("duplicate", event_id, user, channel)
            return
        await _handle_user_message(event, event_id, user, channel, client, deps)


def _slack_event(reason: str, event_id: str | None, user: str, channel: str) -> None:
    obs.event(log, "slack_event", reason=reason, event_id=event_id, user=user, channel=channel)


async def _handle_user_message(
    event: dict[str, Any],
    event_id: str | None,
    user: str,
    channel: str,
    client: SlackClient,
    deps: Deps,
) -> None:
    thread = reply_thread(event)

    # First, so the notices below can't be used to make the bot spam a channel either.
    if not deps.limiter.allow(user):
        _slack_event("rate_limited", event_id, user, channel)
        if deps.limiter.should_warn(user):
            await post(client, channel, thread, RATE_LIMITED)
        return
    if not is_dm(event) and channel not in deps.allowed_channels:
        _slack_event("not_allowed", event_id, user, channel)
        await post(client, channel, thread, NOT_ENABLED)
        return
    text = strip_mention(event.get("text", ""), deps.bot_user_id)
    if not text:
        _slack_event("empty", event_id, user, channel)
        await post(client, channel, thread, EMPTY_HINT)
        return
    _slack_event("accepted", event_id, user, channel)

    try:
        await client.reactions_add(channel=channel, name=REACTION, timestamp=event["ts"])
    except Exception:  # cosmetic: never stop the turn for it
        log.warning("could not add reaction in %s", channel, exc_info=True)

    async def notify(message: str) -> None:
        await post(client, channel, thread, message)

    ctx = ToolContext(
        jobs=ThreadJobs(deps.jobs, notify),
        confirm=(
            deps.confirmations.asker(channel, thread, user) if deps.confirmations else no_confirm
        ),
        # On the run row, so a restart can tell this thread its run was interrupted.
        origin={"transport": "slack", "channel": channel, "thread_ts": thread},
    )
    key = conversation_key(event)
    entry = deps.store.get(key)
    async with entry.lock:
        may_save = await deps.store.restore(key, entry)
        try:
            reply = await run_agent(entry.conversation, text, ctx, deps.llm, _trace)
        except Exception as e:  # a bug in one turn must not reach Slack as a traceback
            log.exception("turn failed in %s", key)
            reply = FAILED.format(type(e).__name__)
            may_save = False  # run_agent kept nothing from this turn
        finally:
            deps.store.touch(entry)
        # Reply first, so a slow DB delays only the save. Still under the lock: the next
        # message in this thread starts after the save, from the saved history.
        await post(client, channel, thread, reply)
        if may_save:
            await deps.store.save(key, entry)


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
        task.add_done_callback(done)

    def done(task: asyncio.Task[None]) -> None:
        tasks.discard(task)
        # handle_message catches turn errors; anything else (a malformed event) is a bug that
        # would otherwise only show as "Task exception was never retrieved" at GC time.
        if not task.cancelled() and (e := task.exception()) is not None:
            log.error("handling an event failed", exc_info=e)

    @app.event("app_mention")
    async def on_mention(body: dict[str, Any], client: Any) -> None:
        spawn(body, client)

    @app.event("message")
    async def on_message(body: dict[str, Any], client: Any) -> None:
        if is_dm(body.get("event", {})):  # channel messages arrive as app_mention instead
            spawn(body, client)

    @app.action(re.compile(f"^({YES_ACTION}|{NO_ACTION})$"))
    async def on_confirm(
        ack: Callable[[], Awaitable[None]], body: dict[str, Any], client: Any
    ) -> None:
        await ack()  # within 3 s, or Slack shows the user an error
        if deps.confirmations is not None:
            await handle_action(body, client, deps.confirmations)

    return app


async def main() -> None:
    from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler

    bot_token, app_token = os.environ["SLACK_BOT_TOKEN"], os.environ["SLACK_APP_TOKEN"]
    channels = allowed_channels(os.environ)
    llm = SerializedLLM(OpenAICompatLLM())
    jobs = JobRunner(notify=_unrouted)

    # The bot's own user id, to strip its mention from messages. Placeholder until auth_test.
    store = ConversationStore(PgConversationRepo("slack"))
    deps = Deps(llm=llm, jobs=jobs, bot_user_id="", allowed_channels=channels, store=store)
    app = build_app(deps, bot_token)
    deps.confirmations = Confirmations(app.client)
    deps.bot_user_id = (await app.client.auth_test())["user_id"]
    log.info("connected as %s; allowed channels: %s", deps.bot_user_id, sorted(channels) or "none")
    await recover(app.client, store, lambda: interrupt_runs("slack"))
    purger = asyncio.create_task(purge_forever(store))  # referenced: lives as long as main
    try:
        await AsyncSocketModeHandler(app, app_token).start_async()
    finally:
        purger.cancel()


INTERRUPTED_NOTICE = "❌ {label} was interrupted by a restart (run {run_id}). Ask again to retry."


async def recover(
    client: SlackClient,
    store: ConversationStore,
    interrupted: Callable[[], Awaitable[list[dict[str, Any]]]],
) -> None:
    """Startup (Phase 9): forget threads idle past retention, then fail this bot's runs that a
    restart cut short and tell each one's thread. Every step logs and carries on: the bot
    starts even with the DB down. Assumes one bot process (a second would fail our runs)."""
    try:
        await store.purge(timedelta(days=CONVERSATION_RETENTION_DAYS))
    except Exception:
        log.warning("could not purge old conversations", exc_info=True)
    try:
        rows = await interrupted()
    except Exception:
        log.warning("could not check for interrupted runs", exc_info=True)
        return
    for row in rows:
        # These rows are already failed: one bad row must not cost the others their notice.
        try:
            await _notify_interrupted(client, row)
        except Exception:
            log.warning("could not report interrupted run %s", row.get("id"), exc_info=True)


async def _notify_interrupted(client: SlackClient, row: dict[str, Any]) -> None:
    origin = row.get("origin") or {}
    channel = origin.get("channel")
    with obs.bind(run_id=row["id"], report_type=row["report_type"]):
        obs.event(log, "run_interrupted", channel=channel)
    if channel:
        label = report_label(row["report_type"], row["month"])
        text = INTERRUPTED_NOTICE.format(label=label, run_id=row["id"])
        await post(client, channel, origin.get("thread_ts"), text)


async def purge_forever(store: ConversationStore, every: float = PURGE_EVERY) -> None:
    """Retention while the bot runs: purge once per `every` seconds; errors are logged."""
    while True:
        await asyncio.sleep(every)
        try:
            await store.purge(timedelta(days=CONVERSATION_RETENTION_DAYS))
        except Exception:
            log.warning("could not purge old conversations", exc_info=True)


async def _unrouted(text: str) -> None:
    # Every Slack run is submitted with its thread's notify; this only catches a bug.
    log.error("job notification with no thread: %s", text)


LOG_FILE = "slider-agent-slack.log"


def run() -> None:
    obs.setup_logging("slack", file=obs.log_path(LOG_FILE), stderr=True)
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
