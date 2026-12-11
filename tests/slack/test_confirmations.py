"""slack_app.Confirmations / handle_action: Yes/No buttons only the requester may press (FR-4).

AC-4.1: requester Yes → True, No → False; another user → no effect plus an ephemeral notice;
timeout → False and the message is edited. No network: the Slack client is a fake that
records posts, updates and ephemeral notices.
"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

import pytest

import pipeline
from agent.jobs import JobRunner
from slack_app import (
    EXPIRED,
    NO_ACTION,
    NO_LABEL,
    TIMED_OUT,
    YES_ACTION,
    YES_LABEL,
    Confirmations,
    Deps,
    handle_action,
)
from slack_app import (
    handle_message as handle_slack_message,
)
from slides import deck_url
from tests.agent.test_loop import ScriptedLLM, turn
from tests.slack.test_slack_app import make_deps, mention, never_notify

TIMEOUT = 5.0  # seconds; only reached when something is broken
QUESTION = "Replace the September deck?"

# --- fakes -----------------------------------------------------------------------------


@dataclass(frozen=True)
class ButtonPost:
    channel: str
    thread_ts: str | None
    text: str | None
    blocks: list[dict[str, Any]] | None
    ts: str


@dataclass(frozen=True)
class Update:
    channel: str
    ts: str
    text: str | None
    blocks: list[dict[str, Any]] | None


@dataclass(frozen=True)
class Ephemeral:
    channel: str
    user: str
    text: str | None
    thread_ts: str | None


class FakeButtons:
    """Satisfies `slack_app.ButtonClient` (and `SlackClient`); records every call."""

    def __init__(self, *, post_fails: bool = False, update_fails: bool = False) -> None:
        self.post_fails, self.update_fails = post_fails, update_fails
        self.posts: list[ButtonPost] = []
        self.updates: list[Update] = []
        self.ephemerals: list[Ephemeral] = []
        self.reactions: list[tuple[str, str, str]] = []

    async def chat_postMessage(
        self,
        *,
        channel: str,
        text: str | None = None,
        thread_ts: str | None = None,
        blocks: Any = None,
    ) -> Any:
        ts = f"100.{len(self.posts) + 1}"
        self.posts.append(
            ButtonPost(channel, thread_ts, text, list(blocks) if blocks else None, ts)
        )
        if self.post_fails:
            raise RuntimeError("slack down")
        return {"ok": True, "ts": ts}

    async def chat_update(
        self, *, channel: str, ts: str, text: str | None = None, blocks: Any = None
    ) -> Any:
        self.updates.append(Update(channel, ts, text, list(blocks) if blocks else None))
        if self.update_fails:
            raise RuntimeError("message_not_found")
        return {"ok": True}

    async def chat_postEphemeral(
        self, *, channel: str, user: str, text: str | None = None, thread_ts: str | None = None
    ) -> Any:
        self.ephemerals.append(Ephemeral(channel, user, text, thread_ts))
        return {"ok": True}

    async def reactions_add(self, *, channel: str, name: str, timestamp: str) -> Any:
        self.reactions.append((channel, name, timestamp))
        return {"ok": True}

    def button_posts(self) -> list[ButtonPost]:
        return [p for p in self.posts if p.blocks]


async def wait_for(condition: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.001)

    await asyncio.wait_for(poll(), TIMEOUT)


def buttons(post: ButtonPost) -> list[dict[str, Any]]:
    assert post.blocks is not None
    actions = [b for b in post.blocks if b["type"] == "actions"]
    assert len(actions) == 1
    elements: list[dict[str, Any]] = actions[0]["elements"]
    return elements


def token_of(post: ButtonPost) -> str:
    value: str = buttons(post)[0]["value"]
    return value


def press(
    token: str,
    *,
    yes: bool,
    user: str = "U1",
    channel: str = "C1",
    thread_ts: str | None = "T1",
) -> dict[str, Any]:
    """A block_actions body as Bolt hands it to the action listener."""
    message: dict[str, Any] = {"ts": "100.1"}
    if thread_ts is not None:
        message["thread_ts"] = thread_ts
    return {
        "type": "block_actions",
        "actions": [{"action_id": YES_ACTION if yes else NO_ACTION, "value": token}],
        "user": {"id": user},
        "channel": {"id": channel},
        "message": message,
    }


async def start_ask(
    conf: Confirmations, slack: FakeButtons, *, thread_ts: str | None = "T1"
) -> tuple[asyncio.Task[bool], str]:
    before = len(slack.posts)
    task = asyncio.create_task(conf.ask("C1", thread_ts, "U1", QUESTION))
    await wait_for(lambda: len(slack.posts) > before)
    return task, token_of(slack.posts[-1])


def has_actions(blocks: list[dict[str, Any]] | None) -> bool:
    return any(b["type"] == "actions" for b in blocks or [])


# --- requester answers -----------------------------------------------------------------


@pytest.mark.parametrize(("yes", "label"), [(True, YES_LABEL), (False, NO_LABEL)])
async def test_requester_answer_is_returned_and_message_updated_once(yes: bool, label: str) -> None:
    slack = FakeButtons()
    conf = Confirmations(slack)
    task, token = await start_ask(conf, slack)
    assert conf.pending == 1
    assert not task.done()

    await handle_action(press(token, yes=yes), slack, conf)

    assert await asyncio.wait_for(task, TIMEOUT) is yes
    assert conf.pending == 0
    assert slack.ephemerals == []
    assert len(slack.updates) == 1
    update = slack.updates[0]
    assert (update.channel, update.ts) == ("C1", "100.1")
    assert update.text is not None
    assert QUESTION in update.text
    assert f"<@U1> chose: {label}" in update.text
    assert update.blocks is not None
    assert not has_actions(update.blocks)
    assert update.blocks[0]["text"]["text"] == update.text


async def test_question_posted_in_thread_with_text_and_buttons() -> None:
    slack = FakeButtons()
    conf = Confirmations(slack)
    task, token = await start_ask(conf, slack)

    post = slack.posts[0]
    assert (post.channel, post.thread_ts, post.text) == ("C1", "T1", QUESTION)
    assert post.blocks is not None
    assert post.blocks[0]["text"]["text"] == QUESTION
    yes_button, no_button = buttons(post)
    assert yes_button["action_id"] == YES_ACTION
    assert yes_button["text"]["text"] == YES_LABEL
    assert yes_button["style"] == "danger"
    assert no_button["action_id"] == NO_ACTION
    assert no_button["text"]["text"] == NO_LABEL
    assert "style" not in no_button
    assert yes_button["value"] == no_button["value"] == token
    assert token

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_tokens_differ_and_concurrent_questions_resolve_independently() -> None:
    slack = FakeButtons()
    conf = Confirmations(slack)
    first, token1 = await start_ask(conf, slack, thread_ts="T1")
    second, token2 = await start_ask(conf, slack, thread_ts="T2")
    assert token1 != token2
    assert conf.pending == 2

    await handle_action(press(token2, yes=False, thread_ts="T2"), slack, conf)
    assert await asyncio.wait_for(second, TIMEOUT) is False
    assert not first.done()
    assert conf.pending == 1

    await handle_action(press(token1, yes=True), slack, conf)
    assert await asyncio.wait_for(first, TIMEOUT) is True
    assert conf.pending == 0
    assert [u.ts for u in slack.updates] == ["100.2", "100.1"]
    assert slack.ephemerals == []


# --- someone else, unknown and expired tokens ------------------------------------------


async def test_other_user_press_has_no_effect_and_gets_ephemeral_notice() -> None:
    slack = FakeButtons()
    conf = Confirmations(slack)
    task, token = await start_ask(conf, slack)

    await handle_action(press(token, yes=True, user="U2"), slack, conf)
    await asyncio.sleep(0)

    assert not task.done()
    assert conf.pending == 1
    assert slack.updates == []
    assert slack.ephemerals == [Ephemeral("C1", "U2", "Only <@U1> can confirm this.", "T1")]

    # The requester can still answer.
    await handle_action(press(token, yes=False), slack, conf)
    assert await asyncio.wait_for(task, TIMEOUT) is False
    assert len(slack.updates) == 1
    assert len(slack.ephemerals) == 1


async def test_unknown_token_gets_expired_notice() -> None:
    slack = FakeButtons()
    conf = Confirmations(slack)

    await handle_action(press("no-such-token", yes=True), slack, conf)

    assert slack.ephemerals == [Ephemeral("C1", "U1", EXPIRED, "T1")]
    assert slack.updates == []


async def test_second_press_after_answer_gets_expired_notice() -> None:
    slack = FakeButtons()
    conf = Confirmations(slack)
    task, token = await start_ask(conf, slack)
    await handle_action(press(token, yes=True), slack, conf)
    assert await asyncio.wait_for(task, TIMEOUT) is True

    await handle_action(press(token, yes=False), slack, conf)

    assert slack.ephemerals == [Ephemeral("C1", "U1", EXPIRED, "T1")]
    assert len(slack.updates) == 1


async def test_press_without_channel_or_user_posts_nothing() -> None:
    slack = FakeButtons()
    conf = Confirmations(slack)
    body = press("no-such-token", yes=True)
    del body["channel"]

    await handle_action(body, slack, conf)

    assert slack.ephemerals == []


# --- timeout ---------------------------------------------------------------------------


async def test_timeout_is_no_and_message_edited_then_press_expired() -> None:
    slack = FakeButtons()
    conf = Confirmations(slack, timeout=0.01)
    task, token = await start_ask(conf, slack)

    assert await asyncio.wait_for(task, TIMEOUT) is False
    assert conf.pending == 0
    assert len(slack.updates) == 1
    update = slack.updates[0]
    assert update.ts == "100.1"
    assert update.text is not None
    assert TIMED_OUT in update.text
    assert QUESTION in update.text
    assert not has_actions(update.blocks)

    await handle_action(press(token, yes=True), slack, conf)
    assert slack.ephemerals == [Ephemeral("C1", "U1", EXPIRED, "T1")]
    assert len(slack.updates) == 1


# --- Slack failures and cancellation ---------------------------------------------------


async def test_post_failure_is_no_and_nothing_pending() -> None:
    slack = FakeButtons(post_fails=True)
    conf = Confirmations(slack)

    result = await asyncio.wait_for(conf.ask("C1", "T1", "U1", QUESTION), TIMEOUT)

    assert result is False
    assert conf.pending == 0
    assert len(slack.posts) == 1  # attempted
    assert slack.updates == []


class NoTsButtons(FakeButtons):
    """A post that "succeeds" but whose response has no `ts` (e.g. an unexpected shape)."""

    async def chat_postMessage(
        self,
        *,
        channel: str,
        text: str | None = None,
        thread_ts: str | None = None,
        blocks: Any = None,
    ) -> Any:
        await super().chat_postMessage(
            channel=channel, text=text, thread_ts=thread_ts, blocks=blocks
        )
        return {"ok": True}


async def test_post_response_without_ts_is_no_and_nothing_pending() -> None:
    slack = NoTsButtons()
    conf = Confirmations(slack, timeout=TIMEOUT)

    result = await asyncio.wait_for(conf.ask("C1", "T1", "U1", QUESTION), TIMEOUT)

    assert result is False
    assert conf.pending == 0
    assert len(slack.posts) == 1
    assert slack.updates == []


async def test_update_failure_still_returns_the_answer() -> None:
    slack = FakeButtons(update_fails=True)
    conf = Confirmations(slack)
    task, token = await start_ask(conf, slack)

    await handle_action(press(token, yes=True), slack, conf)

    assert await asyncio.wait_for(task, TIMEOUT) is True
    assert len(slack.updates) == 1  # attempted, failed, swallowed
    assert conf.pending == 0


async def test_cancelled_ask_leaves_nothing_pending() -> None:
    slack = FakeButtons()
    conf = Confirmations(slack)
    task, token = await start_ask(conf, slack)
    assert conf.pending == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert conf.pending == 0
    await handle_action(press(token, yes=True), slack, conf)
    assert slack.ephemerals == [Ephemeral("C1", "U1", EXPIRED, "T1")]


async def test_asker_binds_channel_thread_and_requester() -> None:
    slack = FakeButtons()
    conf = Confirmations(slack)
    confirm = conf.asker("C7", "T7", "U7")

    async def ask() -> bool:
        return await confirm(QUESTION)

    task = asyncio.create_task(ask())
    await wait_for(lambda: len(slack.posts) == 1)
    token = token_of(slack.posts[0])
    assert (slack.posts[0].channel, slack.posts[0].thread_ts) == ("C7", "T7")

    await handle_action(press(token, yes=True, user="U1", channel="C7"), slack, conf)
    assert not task.done()
    await handle_action(press(token, yes=True, user="U7", channel="C7"), slack, conf)
    assert await asyncio.wait_for(task, TIMEOUT) is True


# --- end to end through handle_message -------------------------------------------------


@pytest.fixture
def claims(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, date, bool]]:
    """A deck is on record for every month; claims and executions are stubbed."""
    recorded: list[tuple[str, date, bool]] = []

    def existing_deck(fn: Callable[..., Any], *args: Any) -> dict[str, Any]:
        return {"deck_id": "old-deck"}

    def claim(
        key: str, month: date, *, replace: bool = True, origin: dict[str, Any] | None = None
    ) -> pipeline.Run:
        recorded.append((key, month, replace))
        return pipeline.Run(
            run_id=len(recorded), report_key=key, month=month, template_id="t", replace=replace
        )

    monkeypatch.setattr("agent.tools._query", existing_deck)
    monkeypatch.setattr("agent.tools.pipeline.claim_run", claim)
    monkeypatch.setattr("agent.jobs.pipeline.execute_run", lambda run: "new-deck")
    return recorded


def regenerate_llm(month: str) -> ScriptedLLM:
    args = json.dumps({"report_type": "mbr", "month": month, "regenerate": True})
    return ScriptedLLM([turn(None, ("c1", "generate_report", args)), turn("Done.")])


def with_buttons(llm: ScriptedLLM, slack: FakeButtons) -> tuple[Deps, Confirmations]:
    deps = make_deps(llm, jobs=JobRunner(notify=never_notify))
    conf = Confirmations(slack)
    deps.confirmations = conf
    return deps, conf


async def test_regenerate_confirmed_with_yes_claims_with_replace_and_submits(
    claims: list[tuple[str, date, bool]],
) -> None:
    slack = FakeButtons()
    llm = regenerate_llm("2025-09")
    deps, conf = with_buttons(llm, slack)

    turn_task = asyncio.create_task(
        handle_slack_message(mention("redo september", ts="1.0"), slack, deps)
    )
    await wait_for(lambda: bool(slack.button_posts()))
    question = slack.button_posts()[0]
    assert (question.channel, question.thread_ts) == ("C1", "1.0")
    assert question.text is not None
    assert "September 2025" in question.text
    assert deck_url("old-deck") in question.text
    assert claims == []

    await handle_action(press(token_of(question), yes=True, thread_ts="1.0"), slack, conf)
    assert conf.pending == 0
    await asyncio.wait_for(turn_task, TIMEOUT)
    await asyncio.wait_for(deps.jobs.wait(), TIMEOUT)

    assert claims == [("mbr", date(2025, 9, 1), True)]
    tool_result = json.loads(llm.requests[1][0][-1]["content"])
    assert tool_result["status"] == "started"
    assert slack.ephemerals == []
    assert len(slack.updates) == 1
    texts = [p.text for p in slack.posts if not p.blocks]
    assert texts[0] == "Done."
    assert deck_url("new-deck") in (texts[1] or "")
    assert all(p.thread_ts == "1.0" for p in slack.posts)


async def test_regenerate_answered_no_is_declined_and_nothing_claimed(
    claims: list[tuple[str, date, bool]],
) -> None:
    slack = FakeButtons()
    llm = regenerate_llm("2025-10")
    deps, conf = with_buttons(llm, slack)

    turn_task = asyncio.create_task(
        handle_slack_message(mention("redo october", ts="2.0"), slack, deps)
    )
    await wait_for(lambda: bool(slack.button_posts()))
    question = slack.button_posts()[0]
    assert question.thread_ts == "2.0"

    await handle_action(press(token_of(question), yes=False, thread_ts="2.0"), slack, conf)
    await asyncio.wait_for(turn_task, TIMEOUT)

    assert claims == []
    assert deps.jobs.active == 0
    tool_result = json.loads(llm.requests[1][0][-1]["content"])
    assert tool_result["status"] == "declined"
    assert tool_result["deck_url"] == deck_url("old-deck")
    assert [p.text for p in slack.posts if not p.blocks] == ["Done."]
    assert len(slack.updates) == 1
    assert slack.updates[0].text is not None
    assert f"chose: {NO_LABEL}" in slack.updates[0].text
