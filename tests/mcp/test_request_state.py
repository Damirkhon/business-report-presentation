"""Modern-era rounds driven by hand, and the sealed `requestState` (AC-3.2, AC-3.3, FR-3b).

`build_server` installs the SDK's `RequestStateBoundary`: the `requestState` on the wire is an
opaque sealed token (bound to the method, tool and arguments, with an expiry); the handler
still sees the plain `fingerprint(question)`. A forged, tampered or rebound token is refused
with -32602 before the handler runs. Rounds are driven with
`c.session.call_tool(..., allow_input_required=True)` so each one can be inspected.
"""

from typing import Any

import mcp_types as types
import pytest
from mcp.shared.exceptions import MCPError

import mcp_server
from slides import deck_url
from tests.mcp.fakes import EXISTING, SEP, FakeClaim, FakeDB, FakeJobs, connect, payload

REGEN = {"report_type": "mbr", "month": "2026-09", "regenerate": True}
KEY = mcp_server.CONFIRM_KEY
YES = types.ElicitResult(action="accept", content={"replace": True})
NO = types.ElicitResult(action="decline")
INVALID_PARAMS = -32602


class NeverAsked:
    """Declares the elicitation capability; the rounds here are manual, so it must not run."""

    def __init__(self) -> None:
        self.asked: list[types.ElicitRequestParams] = []

    async def __call__(self, context: Any, params: types.ElicitRequestParams) -> types.ElicitResult:
        self.asked.append(params)
        return NO


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> FakeDB:
    """Overrides the conftest fixture: an existing deck, so regenerate asks."""
    fake = FakeDB(latest_succeeded=EXISTING)
    monkeypatch.setattr("agent.tools._query", fake)
    return fake


def the_question(result: object) -> str:
    """The single elicitation of an InputRequiredResult (AC-3.2), returned as its message."""
    assert isinstance(result, types.InputRequiredResult)
    assert result.input_requests is not None
    assert list(result.input_requests) == [KEY]
    request = result.input_requests[KEY]
    assert isinstance(request, types.ElicitRequest)
    assert isinstance(request.params, types.ElicitRequestFormParams)
    assert request.params.requested_schema == mcp_server.CONFIRM_SCHEMA
    return request.params.message


def assert_sealed(result: types.InputRequiredResult, question: str) -> str:
    state = result.request_state
    assert isinstance(state, str) and state
    assert state != mcp_server.fingerprint(question)  # opaque on the wire, not the plain hash
    return state


async def test_rounds_with_sealed_state(fake_db: FakeDB, claim: FakeClaim, jobs: FakeJobs) -> None:
    cb = NeverAsked()
    async with connect("auto", jobs, confirm=True, elicitation_callback=cb) as c:
        s = c.session
        first = await s.call_tool("generate_report", REGEN, allow_input_required=True)
        question = the_question(first)
        assert deck_url("old-deck") in question
        assert isinstance(first, types.InputRequiredResult)
        state = assert_sealed(first, question)
        assert claim.calls == [] and jobs.submitted == []  # AC-3b.1: first round has no effects

        # a yes without the echoed state is not used: asked again, nothing claimed
        no_state = await s.call_tool(
            "generate_report", REGEN, input_responses={KEY: YES}, allow_input_required=True
        )
        assert the_question(no_state) == question
        assert claim.calls == []

        # yes + the genuine sealed state → started, claimed and submitted once
        done = await s.call_tool(
            "generate_report",
            REGEN,
            input_responses={KEY: YES},
            request_state=state,
            allow_input_required=True,
        )

    assert isinstance(done, types.CallToolResult)
    data = payload(done)
    assert data["status"] == "started"
    assert data["note"] == mcp_server.STARTED_NOTE
    assert claim.calls == [("mbr", SEP, True)]
    assert len(jobs.submitted) == 1
    assert cb.asked == []


async def test_retry_with_no_declines(fake_db: FakeDB, claim: FakeClaim, jobs: FakeJobs) -> None:
    async with connect("auto", jobs, confirm=True, elicitation_callback=NeverAsked()) as c:
        first = await c.session.call_tool("generate_report", REGEN, allow_input_required=True)
        assert isinstance(first, types.InputRequiredResult)
        result = await c.session.call_tool(
            "generate_report",
            REGEN,
            input_responses={KEY: NO},
            request_state=first.request_state,
            allow_input_required=True,
        )

    assert isinstance(result, types.CallToolResult)
    assert result.is_error is False
    assert payload(result)["status"] == "declined"
    assert claim.calls == [] and jobs.submitted == []


async def test_deck_changed_between_rounds_asks_again(
    monkeypatch: pytest.MonkeyPatch, fake_db: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    """AC-3.3: a yes given for old-deck must never replace new-deck. The genuine sealed state
    from round 1 unseals fine, but its fingerprint is of the old question: ask again."""
    async with connect("auto", jobs, confirm=True, elicitation_callback=NeverAsked()) as c:
        s = c.session
        first = await s.call_tool("generate_report", REGEN, allow_input_required=True)
        assert isinstance(first, types.InputRequiredResult)
        assert deck_url("old-deck") in the_question(first)

        changed = FakeDB(latest_succeeded={**EXISTING, "deck_id": "new-deck"})
        monkeypatch.setattr("agent.tools._query", changed)

        second = await s.call_tool(
            "generate_report",
            REGEN,
            input_responses={KEY: YES},
            request_state=first.request_state,
            allow_input_required=True,
        )
        new_question = the_question(second)
        assert deck_url("new-deck") in new_question
        assert "old-deck" not in new_question
        assert isinstance(second, types.InputRequiredResult)
        assert_sealed(second, new_question)
        assert claim.calls == [] and jobs.submitted == []

        done = await s.call_tool(
            "generate_report",
            REGEN,
            input_responses={KEY: YES},
            request_state=second.request_state,
            allow_input_required=True,
        )

    assert isinstance(done, types.CallToolResult)
    assert payload(done)["status"] == "started"
    assert claim.calls == [("mbr", SEP, True)]
    assert len(jobs.submitted) == 1


def _tampered(token: str) -> str:
    i = len(token) // 2
    return token[:i] + ("A" if token[i] != "A" else "B") + token[i + 1 :]


@pytest.mark.parametrize("forge", ["raw-fingerprint", "one-char-changed", "garbage"])
async def test_forged_state_is_rejected(
    forge: str, fake_db: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    async with connect("auto", jobs, confirm=True, elicitation_callback=NeverAsked()) as c:
        first = await c.session.call_tool("generate_report", REGEN, allow_input_required=True)
        question = the_question(first)
        assert isinstance(first, types.InputRequiredResult)
        assert first.request_state is not None
        state = {
            "raw-fingerprint": mcp_server.fingerprint(question),
            "one-char-changed": _tampered(first.request_state),
            "garbage": "not-a-token",
        }[forge]

        with pytest.raises(MCPError) as excinfo:
            await c.session.call_tool(
                "generate_report",
                REGEN,
                input_responses={KEY: YES},
                request_state=state,
                allow_input_required=True,
            )

    assert excinfo.value.code == INVALID_PARAMS
    assert excinfo.value.message == "Invalid or expired requestState"
    assert claim.calls == [] and jobs.submitted == []


async def test_state_replayed_with_other_arguments_is_rejected(
    fake_db: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    """The token is bound to the tool's arguments: a yes for September can't start August."""
    async with connect("auto", jobs, confirm=True, elicitation_callback=NeverAsked()) as c:
        first = await c.session.call_tool("generate_report", REGEN, allow_input_required=True)
        assert isinstance(first, types.InputRequiredResult)

        with pytest.raises(MCPError) as excinfo:
            await c.session.call_tool(
                "generate_report",
                {**REGEN, "month": "2026-08"},
                input_responses={KEY: YES},
                request_state=first.request_state,
                allow_input_required=True,
            )

    assert excinfo.value.code == INVALID_PARAMS
    assert claim.calls == [] and jobs.submitted == []


async def test_handshake_era_ignores_input_responses(
    fake_db: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    """Reviewer #4: in the handshake era only the live elicitation counts; a yes smuggled in
    `input_responses` is ignored, the user is asked, and their "no" wins."""
    cb = NeverAsked()  # answers decline
    async with connect("legacy", jobs, confirm=True, elicitation_callback=cb) as c:
        result = await c.session.call_tool(
            "generate_report", REGEN, input_responses={KEY: YES}, allow_input_required=True
        )

    assert len(cb.asked) == 1
    assert isinstance(result, types.CallToolResult)
    assert payload(result)["status"] == "declined"
    assert claim.calls == [] and jobs.submitted == []


async def test_handshake_era_rejects_unsealed_state(
    fake_db: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    """The boundary runs in both eras: a made-up requestState is refused before the handler."""
    cb = NeverAsked()
    async with connect("legacy", jobs, confirm=True, elicitation_callback=cb) as c:
        with pytest.raises(MCPError) as excinfo:
            await c.session.call_tool(
                "generate_report",
                REGEN,
                input_responses={KEY: YES},
                request_state=mcp_server.fingerprint("anything"),
                allow_input_required=True,
            )

    assert excinfo.value.code == INVALID_PARAMS
    assert cb.asked == []
    assert claim.calls == [] and jobs.submitted == []
