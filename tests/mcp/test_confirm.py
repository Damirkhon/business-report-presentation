"""mcp_server.make_confirm: D5 confirmation via elicitation in both eras (FR-3, FR-3b).

Every case regenerates the September MBR while a deck exists, and counts claims and submits.
Handshake era ("legacy"): the server asks mid-call through `elicitation/create`. Modern era
("auto" → 2026-07-28): the server returns `InputRequiredResult`, and the SDK Client answers
it through the same `elicitation_callback` and retries.
"""

import asyncio
from typing import Any

import mcp_types as types
import pytest
from mcp.client.session import ClientRequestContext

import mcp_server
from agent.llm import ToolCall
from agent.tools import ToolContext, execute_tool
from slides import deck_url
from tests.mcp.fakes import (
    EXISTING,
    SEP,
    TODAY,
    FakeClaim,
    FakeDB,
    FakeJobs,
    Mode,
    connect,
    payload,
)

REGEN = {"report_type": "mbr", "month": "2026-09", "regenerate": True}


@pytest.fixture
def existing(monkeypatch: pytest.MonkeyPatch) -> FakeDB:
    fake = FakeDB(latest_succeeded=EXISTING)
    monkeypatch.setattr("agent.tools._query", fake)
    return fake


async def expected_question() -> str:
    """The question generate_report builds, captured through a plain execute_tool call."""
    asked: list[str] = []

    async def no(question: str) -> bool:
        asked.append(question)
        return False

    ctx = ToolContext(jobs=FakeJobs(), confirm=no, today=lambda: TODAY)
    await execute_tool(ToolCall("q", "generate_report", REGEN), ctx)
    assert len(asked) == 1
    return asked[0]


class Elicit:
    """An elicitation callback that records what it was asked and gives a fixed answer."""

    def __init__(
        self,
        answer: types.ElicitResult | None = None,
        *,
        raises: Exception | None = None,
        hang: bool = False,
        claim: FakeClaim | None = None,
        jobs: FakeJobs | None = None,
    ) -> None:
        self.answer = answer
        self.raises = raises
        self.hang = hang
        self.claim = claim
        self.jobs = jobs
        self.asked: list[types.ElicitRequestParams] = []
        self.claims_when_asked: list[int] = []
        self.submits_when_asked: list[int] = []

    async def __call__(
        self, context: ClientRequestContext, params: types.ElicitRequestParams
    ) -> types.ElicitResult | types.ErrorData:
        self.asked.append(params)
        if self.claim is not None:
            self.claims_when_asked.append(len(self.claim.calls))
        if self.jobs is not None:
            self.submits_when_asked.append(len(self.jobs.submitted))
        if self.raises is not None:
            raise self.raises
        if self.hang:
            await asyncio.Event().wait()
        assert self.answer is not None
        return self.answer


YES = types.ElicitResult(action="accept", content={"replace": True})
NO_ANSWERS = {
    "accept-no": types.ElicitResult(action="accept", content={"replace": False}),
    "decline": types.ElicitResult(action="decline"),
    "cancel": types.ElicitResult(action="cancel"),
    "accept-no-content": types.ElicitResult(action="accept", content=None),
    "accept-junk": types.ElicitResult(action="accept", content={"replace": "yes"}),
}


def assert_asked_once(cb: Elicit, question: str) -> None:
    assert len(cb.asked) == 1
    params = cb.asked[0]
    assert isinstance(params, types.ElicitRequestFormParams)
    assert params.message == question
    assert params.requested_schema == mcp_server.CONFIRM_SCHEMA


def assert_declined(result: Any, claim: FakeClaim, jobs: FakeJobs) -> None:
    assert result.is_error is False
    data = payload(result)
    assert data["status"] == "declined"
    assert data["deck_url"] == deck_url("old-deck")
    assert claim.calls == []
    assert jobs.submitted == []


# --- yes → started, in both eras (AC-3.1, AC-3.3, AC-3b.1) -----------------------------


async def test_yes_starts_replacing_run(
    mode: Mode, existing: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    cb = Elicit(YES, claim=claim, jobs=jobs)
    async with connect(mode, jobs, confirm=True, elicitation_callback=cb) as c:
        result = await c.call_tool("generate_report", REGEN)

    assert result.is_error is False
    data = payload(result)
    assert data["status"] == "started"
    assert data["note"] == mcp_server.STARTED_NOTE
    assert_asked_once(cb, await expected_question())
    assert cb.claims_when_asked == [0]  # AC-3b.1: nothing claimed before the answer
    assert cb.submits_when_asked == [0]
    assert claim.calls == [("mbr", SEP, True)]
    assert [(r.run_id, r.replace) for r in jobs.submitted] == [(42, True)]


# --- every non-yes answer → declined, in both eras (AC-3.4) ----------------------------


@pytest.mark.parametrize("answer", list(NO_ANSWERS))
async def test_non_yes_answer_declines(
    mode: Mode, answer: str, existing: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    cb = Elicit(NO_ANSWERS[answer])
    async with connect(mode, jobs, confirm=True, elicitation_callback=cb) as c:
        result = await c.call_tool("generate_report", REGEN)

    assert_declined(result, claim, jobs)
    assert_asked_once(cb, await expected_question())


# --- handshake era only: errors and timeouts (AC-3.4) ----------------------------------


async def test_handshake_callback_error_declines(
    existing: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    cb = Elicit(raises=RuntimeError("client UI crashed"))
    async with connect("legacy", jobs, confirm=True, elicitation_callback=cb) as c:
        result = await c.call_tool("generate_report", REGEN)

    assert_declined(result, claim, jobs)
    assert len(cb.asked) == 1


async def test_handshake_no_answer_declines_after_timeout(
    monkeypatch: pytest.MonkeyPatch, existing: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    monkeypatch.setattr("mcp_server.CONFIRM_TIMEOUT", 0.2)
    cb = Elicit(hang=True)
    async with connect("legacy", jobs, confirm=True, elicitation_callback=cb) as c:
        result = await asyncio.wait_for(c.call_tool("generate_report", REGEN), 10)

    assert_declined(result, claim, jobs)
    assert len(cb.asked) == 1


# --- modern era, rounds driven by hand (AC-3.2, AC-3.3) --------------------------------


async def test_modern_rounds_and_request_state(
    existing: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    question = await expected_question()
    cb = Elicit(YES)  # declares the capability; never called, the rounds are manual
    async with connect("auto", jobs, confirm=True, elicitation_callback=cb) as c:
        first = await c.session.call_tool("generate_report", REGEN, allow_input_required=True)

        # AC-3.2: one form elicitation under the fixed key; state = the question's fingerprint
        assert isinstance(first, types.InputRequiredResult)
        assert first.input_requests is not None
        assert list(first.input_requests) == [mcp_server.CONFIRM_KEY]
        request = first.input_requests[mcp_server.CONFIRM_KEY]
        assert isinstance(request, types.ElicitRequest)
        assert isinstance(request.params, types.ElicitRequestFormParams)
        assert request.params.message == question
        assert request.params.requested_schema == mcp_server.CONFIRM_SCHEMA
        assert first.request_state == mcp_server.fingerprint(question)
        assert claim.calls == [] and jobs.submitted == []

        # AC-3.3: a yes for a different question (stale fingerprint) is never used
        stale = await c.session.call_tool(
            "generate_report",
            REGEN,
            input_responses={mcp_server.CONFIRM_KEY: YES},
            request_state=mcp_server.fingerprint("some other question"),
            allow_input_required=True,
        )
        assert isinstance(stale, types.InputRequiredResult)
        assert stale.request_state == mcp_server.fingerprint(question)
        assert claim.calls == [] and jobs.submitted == []

        # an answer without the echoed state is not used either
        no_state = await c.session.call_tool(
            "generate_report",
            REGEN,
            input_responses={mcp_server.CONFIRM_KEY: YES},
            allow_input_required=True,
        )
        assert isinstance(no_state, types.InputRequiredResult)
        assert claim.calls == []

        # yes + the matching state → started, claimed and submitted once (AC-3b.1)
        done = await c.session.call_tool(
            "generate_report",
            REGEN,
            input_responses={mcp_server.CONFIRM_KEY: YES},
            request_state=first.request_state,
            allow_input_required=True,
        )

    assert isinstance(done, types.CallToolResult)
    data = payload(done)
    assert data["status"] == "started"
    assert data["note"] == mcp_server.STARTED_NOTE
    assert claim.calls == [("mbr", SEP, True)]
    assert len(jobs.submitted) == 1
    assert cb.asked == []


async def test_modern_retry_with_no_declines(
    existing: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    question = await expected_question()
    async with connect("auto", jobs, confirm=True, elicitation_callback=Elicit(YES)) as c:
        result = await c.session.call_tool(
            "generate_report",
            REGEN,
            input_responses={mcp_server.CONFIRM_KEY: NO_ANSWERS["decline"]},
            request_state=mcp_server.fingerprint(question),
            allow_input_required=True,
        )

    assert isinstance(result, types.CallToolResult)
    assert_declined(result, claim, jobs)


# --- no elicitation capability (AC-3.5) ------------------------------------------------


async def test_client_without_elicitation_gets_error(
    mode: Mode, existing: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    async with connect(mode, jobs, confirm=True) as c:
        result = await c.call_tool("generate_report", REGEN)

    assert result.is_error is True
    assert payload(result) == {"error": mcp_server.NO_ELICITATION}
    assert claim.calls == []
    assert jobs.submitted == []


async def test_plain_generate_needs_no_elicitation(
    mode: Mode, fake_db: FakeDB, claim: FakeClaim, jobs: FakeJobs
) -> None:
    """No deck yet: nothing to confirm, so a client without elicitation still starts it."""
    async with connect(mode, jobs, confirm=True) as c:
        result = await c.call_tool("generate_report", {**REGEN, "regenerate": False})

    assert payload(result)["status"] == "started"
    assert claim.calls == [("mbr", SEP, False)]


# --- pure helpers ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("caps", "expected"),
    [
        (None, False),
        (types.ClientCapabilities(), False),
        (types.ClientCapabilities(elicitation=types.ElicitationCapability()), True),
        (
            types.ClientCapabilities(
                elicitation=types.ElicitationCapability(form=types.FormElicitationCapability())
            ),
            True,
        ),
        (
            types.ClientCapabilities(
                elicitation=types.ElicitationCapability(url=types.UrlElicitationCapability())
            ),
            False,
        ),
        (
            types.ClientCapabilities(
                elicitation=types.ElicitationCapability(
                    form=types.FormElicitationCapability(), url=types.UrlElicitationCapability()
                )
            ),
            True,
        ),
    ],
    ids=["none", "no-elicitation", "empty", "form", "url-only", "form-and-url"],
)
def test_supports_form_elicitation(caps: types.ClientCapabilities | None, expected: bool) -> None:
    assert mcp_server.supports_form_elicitation(caps) is expected


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (YES, True),
        (types.ElicitResult(action="accept", content={"replace": True, "extra": "x"}), True),
        *[(a, False) for a in NO_ANSWERS.values()],
        (types.ElicitResult(action="decline", content={"replace": True}), False),
        (types.ElicitResult(action="accept", content={"replace": 1}), False),
        (types.ElicitResult(action="accept", content={}), False),
        ({"action": "accept", "content": {"replace": True}}, False),  # not an ElicitResult
        (None, False),
    ],
)
def test_said_yes(answer: object, expected: bool) -> None:
    assert mcp_server._said_yes(answer) is expected


def test_fingerprint_is_stable_and_per_question() -> None:
    q = "A Monthly Business Review for September 2026 already exists. Replace it?"
    assert mcp_server.fingerprint(q) == mcp_server.fingerprint(q)
    assert mcp_server.fingerprint(q) != mcp_server.fingerprint(q.replace("2026", "2025"))
    assert len(mcp_server.fingerprint(q)) == 64  # sha256 hex
