"""slack_app.build_app: Bolt routes events and button presses to the right handlers.

Real requests go through `app.async_dispatch` in Socket Mode (no signature check). No network:
`AsyncWebClient.auth_test`, which Bolt's single-team authorization calls on the first request,
is stubbed, and `slack_app.handle_message` / `handle_action` are replaced by recorders.
"""

import asyncio
import logging
from typing import Any, ClassVar

import pytest
from slack_bolt.request.async_request import AsyncBoltRequest
from slack_sdk.web.async_client import AsyncWebClient

from slack_app import NO_ACTION, YES_ACTION, Confirmations, Deps, build_app
from tests.agent.test_loop import ScriptedLLM
from tests.slack.test_confirmations import FakeButtons
from tests.slack.test_slack_app import BOT, make_deps

TIMEOUT = 5.0  # seconds; only reached when something is broken


class AuthTestResult(dict[str, Any]):
    """What Bolt reads from `auth.test`: `.get(...)` and `.headers`."""

    headers: ClassVar[dict[str, str]] = {}


@pytest.fixture(autouse=True)
def no_auth_test(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []

    async def auth_test(self: AsyncWebClient, **kwargs: Any) -> AuthTestResult:
        calls.append(1)
        return AuthTestResult(
            ok=True, user_id=BOT, bot_id="BBOT", team_id="T1", url="https://x.slack.com/"
        )

    monkeypatch.setattr(AsyncWebClient, "auth_test", auth_test)
    return calls


@pytest.fixture
def handled(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    """Bodies that reached `handle_message` / `handle_action`."""
    seen: dict[str, list[dict[str, Any]]] = {"message": [], "action": []}

    async def message(body: dict[str, Any], client: Any, deps: Deps) -> None:
        seen["message"].append(body)

    async def action(body: dict[str, Any], client: Any, confirmations: Confirmations) -> None:
        seen["action"].append(body)

    monkeypatch.setattr("slack_app.handle_message", message)
    monkeypatch.setattr("slack_app.handle_action", action)
    return seen


def deps(*, confirmations: bool = True) -> Deps:
    d = make_deps(ScriptedLLM())
    if confirmations:
        d.confirmations = Confirmations(FakeButtons())
    return d


async def settle() -> None:
    """Wait for everything Bolt and build_app spawned (listeners run after the ack)."""
    for _ in range(3):  # listener tasks spawn handler tasks
        others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if others:
            await asyncio.wait_for(asyncio.gather(*others, return_exceptions=True), TIMEOUT)


async def dispatch(app: Any, body: dict[str, Any]) -> Any:
    response = await app.async_dispatch(AsyncBoltRequest(body=body, mode="socket_mode"))
    await settle()
    return response


def event_body(event: dict[str, Any], event_id: str = "Ev1") -> dict[str, Any]:
    return {
        "type": "event_callback",
        "token": "verification-token",
        "team_id": "T1",
        "api_app_id": "A1",
        "event_id": event_id,
        "event_time": 1700000000,
        "event": {"team": "T1", "event_ts": event.get("ts", "1.0"), **event},
    }


MENTION = {
    "type": "app_mention",
    "user": "U1",
    "channel": "C1",
    "ts": "1.0",
    "text": f"<@{BOT}> hi",
}
DM = {
    "type": "message",
    "channel_type": "im",
    "user": "U1",
    "channel": "D1",
    "ts": "2.0",
    "text": "hi",
}
CHANNEL_MESSAGE = {**DM, "channel_type": "channel", "channel": "C1"}


def block_action(action_id: str) -> dict[str, Any]:
    return {
        "type": "block_actions",
        "team": {"id": "T1", "domain": "x"},
        "user": {"id": "U1", "username": "u1", "team_id": "T1"},
        "api_app_id": "A1",
        "token": "verification-token",
        "trigger_id": "1.2.3",
        "container": {"type": "message", "message_ts": "100.1", "channel_id": "C1"},
        "channel": {"id": "C1", "name": "general"},
        "message": {"ts": "100.1", "thread_ts": "T1", "type": "message", "text": "?"},
        "actions": [
            {
                "type": "button",
                "action_id": action_id,
                "block_id": "b1",
                "value": "token-1",
                "action_ts": "100.2",
            }
        ],
    }


async def test_app_mention_reaches_handle_message(
    handled: dict[str, list[dict[str, Any]]], no_auth_test: list[int]
) -> None:
    app = build_app(deps(), "xoxb-test")
    body = event_body(MENTION)

    response = await dispatch(app, body)

    assert response.status == 200
    assert handled["message"] == [body]
    assert handled["action"] == []
    assert no_auth_test == [1]  # the stub, not the network


async def test_direct_message_reaches_handle_message(
    handled: dict[str, list[dict[str, Any]]],
) -> None:
    app = build_app(deps(), "xoxb-test")
    body = event_body(DM)

    await dispatch(app, body)

    assert handled["message"] == [body]


async def test_channel_message_is_ignored(handled: dict[str, list[dict[str, Any]]]) -> None:
    """Channel messages arrive as `app_mention` too; handling both would answer twice."""
    app = build_app(deps(), "xoxb-test")

    response = await dispatch(app, event_body(CHANNEL_MESSAGE))

    assert response.status == 200
    assert handled["message"] == []


@pytest.mark.parametrize("action_id", [YES_ACTION, NO_ACTION])
async def test_button_press_is_acked_and_reaches_handle_action(
    handled: dict[str, list[dict[str, Any]]], action_id: str
) -> None:
    app = build_app(deps(), "xoxb-test")
    body = block_action(action_id)

    response = await dispatch(app, body)

    assert response.status == 200  # acked; without an ack Bolt answers 404 after a timeout
    assert handled["action"] == [body]
    assert handled["message"] == []


async def test_other_action_ids_are_not_routed(handled: dict[str, list[dict[str, Any]]]) -> None:
    app = build_app(deps(), "xoxb-test")

    response = await dispatch(app, block_action(f"{YES_ACTION}_other"))

    assert response.status == 404  # no listener matched
    assert handled["action"] == []


async def test_button_press_without_confirmations_is_acked_only(
    handled: dict[str, list[dict[str, Any]]],
) -> None:
    app = build_app(deps(confirmations=False), "xoxb-test")

    response = await dispatch(app, block_action(YES_ACTION))

    assert response.status == 200
    assert handled["action"] == []


async def test_exception_in_spawned_handler_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(body: dict[str, Any], client: Any, deps: Deps) -> None:
        raise KeyError("ts")

    monkeypatch.setattr("slack_app.handle_message", broken)
    app = build_app(deps(), "xoxb-test")

    with caplog.at_level(logging.ERROR, logger="slack_app"):
        await dispatch(app, event_body(MENTION))

    records = [r for r in caplog.records if r.name == "slack_app"]
    assert [r.getMessage() for r in records] == ["handling an event failed"]
    assert records[0].exc_info is not None
    assert isinstance(records[0].exc_info[1], KeyError)
