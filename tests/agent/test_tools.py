"""agent/tools.py: validation, dispatch, error shaping and the generate/confirm flow.

No Docker, no network: `agent.tools._query` and `pipeline.claim_run` are stubbed.
"""

import asyncio
import inspect
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import pytest

import db
import pipeline
from agent import tools
from agent.llm import ToolCall
from agent.tools import (
    DEFAULT_LIMIT,
    HANDLERS,
    MAX_ERROR_CHARS,
    MAX_LIMIT,
    TOOL_SCHEMAS,
    ToolContext,
    ToolError,
    check_report_type,
    execute_tool,
    latest_complete_month,
    parse_month,
)
from reports import REPORTS
from slides import deck_url

TODAY = date(2026, 12, 2)
SEP = date(2026, 9, 1)

# --- fakes -----------------------------------------------------------------------------


class FakeJobs:
    def __init__(self) -> None:
        self.submitted: list[pipeline.Run] = []

    def submit(self, run: pipeline.Run) -> None:
        self.submitted.append(run)


class FakeConfirm:
    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.questions: list[str] = []

    async def __call__(self, question: str) -> bool:
        self.questions.append(question)
        return self.answer


class FakeDB:
    """Replaces `_query`: dispatches on the db function it is handed."""

    def __init__(
        self,
        latest_run: dict[str, Any] | None = None,
        latest_succeeded: dict[str, Any] | None = None,
        recent_runs: list[dict[str, Any]] | None = None,
    ) -> None:
        self.results: dict[Callable[..., Any], Any] = {
            db.latest_run: latest_run,
            db.latest_succeeded: latest_succeeded,
            db.recent_runs: recent_runs or [],
        }
        self.calls: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []

    def __call__(self, fn: Callable[..., Any], *args: Any) -> Any:
        self.calls.append((fn, args))
        if fn not in self.results:
            raise AssertionError(f"unexpected db call {fn!r}")
        return self.results[fn]


class FakeClaim:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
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
        if self.error is not None:
            raise self.error
        return pipeline.Run(
            run_id=42, report_key=key, month=month, template_id="tmpl", replace=replace
        )


class Env:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.jobs = FakeJobs()
        self.confirm = FakeConfirm(answer=True)
        self.db = FakeDB()
        self.claim = FakeClaim()
        monkeypatch.setattr("agent.tools._query", self.db)
        monkeypatch.setattr("agent.tools.pipeline.claim_run", self.claim)

    @property
    def ctx(self) -> ToolContext:
        return ToolContext(jobs=self.jobs, confirm=self.confirm, today=lambda: TODAY)

    def use_db(self, fake: FakeDB) -> None:
        self.db = fake
        self.monkeypatch.setattr("agent.tools._query", fake)

    async def call(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        return await execute_tool(ToolCall("call_1", name, arguments), self.ctx)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(monkeypatch)


# --- parse_month / latest_complete_month / check_report_type (AC-2.1) -------------------


def test_parse_month_valid() -> None:
    assert parse_month("2026-09", TODAY) == SEP


def test_parse_month_accepts_latest_complete_month_and_first_month() -> None:
    assert parse_month("2026-11", TODAY) == date(2026, 11, 1)
    assert parse_month("2019-01", TODAY) == date(2019, 1, 1)


@pytest.mark.parametrize("text", ["2026-9", "Sept", "2026-09-01", "26-09", ""])
def test_parse_month_rejects_bad_shape(text: str) -> None:
    with pytest.raises(ToolError, match="YYYY-MM"):
        parse_month(text, TODAY)


def test_parse_month_rejects_invalid_month_number() -> None:
    with pytest.raises(ToolError, match="not a valid month"):
        parse_month("2026-13", TODAY)


def test_parse_month_rejects_before_first_month() -> None:
    with pytest.raises(ToolError, match="no data before 2019-01"):
        parse_month("2018-12", TODAY)


@pytest.mark.parametrize("text", ["2026-12", "2027-01"])
def test_parse_month_rejects_current_and_future_months(text: str) -> None:
    with pytest.raises(ToolError, match="latest complete month is 2026-11"):
        parse_month(text, TODAY)


@pytest.mark.parametrize("value", [None, 202609, ["2026-09"], date(2026, 9, 1)])
def test_parse_month_rejects_non_strings(value: object) -> None:
    with pytest.raises(ToolError, match="must be a string"):
        parse_month(value, TODAY)


def test_latest_complete_month_crosses_year_boundary() -> None:
    assert latest_complete_month(date(2027, 1, 15)) == date(2026, 12, 1)
    assert latest_complete_month(date(2027, 1, 1)) == date(2026, 12, 1)
    assert latest_complete_month(TODAY) == date(2026, 11, 1)


def test_check_report_type() -> None:
    assert check_report_type("mbr") == "mbr"
    for bad in ["nope", "MBR", None, 1]:
        with pytest.raises(ToolError, match="unknown report_type") as info:
            check_report_type(bad)
        assert "available: " + ", ".join(sorted(REPORTS)) in str(info.value)


# --- execute_tool error shaping (AC-2.2) ------------------------------------------------


async def test_unknown_tool(env: Env) -> None:
    result = await env.call("delete_everything", {})
    assert set(result) == {"error"}
    assert "unknown tool 'delete_everything'" in result["error"]
    for name in HANDLERS:
        assert name in result["error"]


async def test_unknown_tool_error_is_truncated(env: Env) -> None:
    """The model controls the name, so the echo of it must be bounded like every other error."""
    result = await env.call("x" * 5000, {})
    assert len(result["error"]) == MAX_ERROR_CHARS


async def test_unparseable_arguments_return_the_parse_error(env: Env) -> None:
    call = ToolCall(
        "c", "get_report_status", None, "arguments are not valid JSON (Expecting value)"
    )
    assert await execute_tool(call, env.ctx) == {
        "error": "arguments are not valid JSON (Expecting value)"
    }


async def test_unparseable_arguments_without_message(env: Env) -> None:
    result = await execute_tool(ToolCall("c", "get_report_status", None), env.ctx)
    assert result == {"error": "arguments could not be read"}


async def test_missing_argument(env: Env) -> None:
    result = await env.call("get_report_status", {"report_type": "mbr"})
    assert set(result) == {"error"}
    assert "invalid arguments for get_report_status" in result["error"]
    assert "month" in result["error"]
    assert env.db.calls == []


async def test_extra_argument(env: Env) -> None:
    result = await env.call(
        "get_report_status", {"report_type": "mbr", "month": "2026-09", "force": True}
    )
    assert "invalid arguments for get_report_status" in result["error"]
    assert "force" in result["error"]
    assert env.db.calls == []


async def test_model_cannot_pass_ctx(env: Env) -> None:
    result = await env.call("list_report_types", {"ctx": "x"})
    assert "invalid arguments for list_report_types" in result["error"]


@pytest.mark.parametrize(
    ("name", "arguments", "fragment"),
    [
        ("get_report_status", {"report_type": "mbr", "month": 202609}, "must be a string"),
        ("get_report_status", {"report_type": "xyz", "month": "2026-09"}, "unknown report_type"),
        (
            "generate_report",
            {"report_type": "mbr", "month": "2026-09", "regenerate": "yes"},
            "regenerate must be true or false",
        ),
        (
            "generate_report",
            {"report_type": "mbr", "month": "2026-09", "regenerate": 1},
            "regenerate must be true or false",
        ),
        ("list_recent_reports", {"limit": "5"}, "limit must be an integer"),
        ("list_recent_reports", {"limit": 5.0}, "limit must be an integer"),
        ("list_recent_reports", {"limit": True}, "limit must be an integer"),
    ],
)
async def test_wrong_argument_types(
    env: Env, name: str, arguments: dict[str, Any], fragment: str
) -> None:
    result = await env.call(name, arguments)
    assert set(result) == {"error"}
    assert fragment in result["error"]
    assert env.db.calls == []
    assert env.claim.calls == []


async def test_unexpected_exception_becomes_error(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(fn: Callable[..., Any], *args: Any) -> Any:
        raise ConnectionError("db is down")

    monkeypatch.setattr("agent.tools._query", boom)
    result = await env.call("get_report_status", {"report_type": "mbr", "month": "2026-09"})
    assert result == {"error": "ConnectionError: db is down"}


async def test_errors_are_truncated(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(fn: Callable[..., Any], *args: Any) -> Any:
        raise ValueError("x" * 1000)

    monkeypatch.setattr("agent.tools._query", boom)
    result = await env.call("list_recent_reports", {})
    assert len(result["error"]) == MAX_ERROR_CHARS
    assert result["error"].startswith("ValueError: xxx")
    assert result["error"].endswith("…")


async def test_cancellation_propagates(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def cancelled(fn: Callable[..., Any], *args: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr("agent.tools._query", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await env.call("list_recent_reports", {})


# --- list_recent_reports (AC-2.3) ------------------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [({}, DEFAULT_LIMIT), ({"limit": 0}, 1), ({"limit": -3}, 1), ({"limit": 500}, MAX_LIMIT)],
)
async def test_limit_is_clamped(env: Env, arguments: dict[str, Any], expected: int) -> None:
    assert await env.call("list_recent_reports", arguments) == {"reports": []}
    assert env.db.calls == [(db.recent_runs, (expected,))]


# --- run views (AC-2.4) ----------------------------------------------------------------

STARTED = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
FINISHED = datetime(2026, 10, 1, 9, 1, 30, tzinfo=UTC)


def full_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": 7,
        "report_type": "mbr",
        "month": SEP,
        "status": "succeeded",
        "step": "slides",
        "deck_id": "deck-abc",
        "error": None,
        "started_at": STARTED,
        "finished_at": FINISHED,
    }
    row.update(overrides)
    return row


async def test_recent_reports_view_is_json_safe(env: Env) -> None:
    env.use_db(FakeDB(recent_runs=[full_row()]))
    result = await env.call("list_recent_reports", {"limit": 3})
    assert result == {
        "reports": [
            {
                "status": "succeeded",
                "report_type": "mbr",
                "step": "slides",
                "month": "2026-09",
                "deck_url": deck_url("deck-abc"),
                "started_at": "2026-10-01T09:00:00+00:00",
                "finished_at": "2026-10-01T09:01:30+00:00",
            }
        ]
    }


async def test_status_view_of_running_run(env: Env) -> None:
    row = {
        "status": "running",
        "step": "build",
        "deck_id": None,
        "error": None,
        "started_at": STARTED,
        "finished_at": None,
    }
    env.use_db(FakeDB(latest_run=row))
    result = await env.call("get_report_status", {"report_type": "mbr", "month": "2026-09"})
    assert result == {
        "report_type": "mbr",
        "month": "2026-09",
        "status": "running",
        "step": "build",
        "started_at": "2026-10-01T09:00:00+00:00",
        "finished_at": None,
    }
    assert env.db.calls == [(db.latest_run, ("mbr", SEP))]


async def test_status_view_shortens_long_error_and_hides_deck_id(env: Env) -> None:
    row = {
        "status": "failed",
        "step": "insights",
        "deck_id": None,
        "error": "E" * 1000,
        "started_at": STARTED,
        "finished_at": FINISHED,
    }
    env.use_db(FakeDB(latest_run=row))
    result = await env.call("get_report_status", {"report_type": "mbr", "month": "2026-09"})
    assert result["status"] == "failed"
    assert len(result["error"]) == MAX_ERROR_CHARS
    assert result["error"].endswith("…")
    assert "deck_id" not in result and "deck_url" not in result


async def test_status_succeeded_exposes_deck_only_as_url(env: Env) -> None:
    row = full_row()
    del row["report_type"], row["month"], row["id"]
    env.use_db(FakeDB(latest_run=row))
    result = await env.call("get_report_status", {"report_type": "mbr", "month": "2026-09"})
    assert "deck_id" not in result
    assert result["deck_url"] == deck_url("deck-abc")
    assert "deck-abc" not in {v for k, v in result.items() if k != "deck_url"}


async def test_status_never_run(env: Env) -> None:
    result = await env.call("get_report_status", {"report_type": "mbr", "month": "2026-09"})
    assert result == {"report_type": "mbr", "month": "2026-09", "status": "never_run"}


async def test_date_values_serialize_to_iso() -> None:
    view = tools._run_view(full_row(started_at=date(2026, 10, 1), finished_at=None))
    assert view["started_at"] == "2026-10-01"
    assert view["finished_at"] is None


# --- list_report_types -----------------------------------------------------------------


async def test_list_report_types(env: Env) -> None:
    result = await env.call("list_report_types", {})
    assert result == {
        "report_types": [
            {"key": r.key, "title": r.title, "description": r.description} for r in REPORTS.values()
        ]
    }
    assert [t["key"] for t in result["report_types"]] == list(REPORTS)
    assert env.db.calls == []


# --- generate_report (AC-3.*) ----------------------------------------------------------

EXISTING = {"id": 3, "deck_id": "old-deck", "finished_at": FINISHED}
GEN = {"report_type": "mbr", "month": "2026-09"}


async def test_generate_when_deck_exists_returns_it(env: Env) -> None:
    env.use_db(FakeDB(latest_succeeded=EXISTING))
    result = await env.call("generate_report", GEN)
    assert result == {
        "report_type": "mbr",
        "month": "2026-09",
        "status": "exists",
        "deck_url": deck_url("old-deck"),
    }
    assert env.db.calls == [(db.latest_succeeded, ("mbr", SEP))]
    assert env.claim.calls == []
    assert env.jobs.submitted == []
    assert env.confirm.questions == []


async def test_regenerate_declined(env: Env) -> None:
    env.use_db(FakeDB(latest_succeeded=EXISTING))
    env.confirm.answer = False
    result = await env.call("generate_report", {**GEN, "regenerate": True})
    assert result == {
        "report_type": "mbr",
        "month": "2026-09",
        "status": "declined",
        "deck_url": deck_url("old-deck"),
        "note": "The user chose to keep the existing deck; nothing was generated.",
    }
    assert len(env.confirm.questions) == 1
    assert deck_url("old-deck") in env.confirm.questions[0]
    assert "September 2026" in env.confirm.questions[0]
    assert env.claim.calls == []
    assert env.jobs.submitted == []


async def test_regenerate_confirmed(env: Env) -> None:
    env.use_db(FakeDB(latest_succeeded=EXISTING))
    result = await env.call("generate_report", {**GEN, "regenerate": True})
    assert result["status"] == "started"
    assert result["run_id"] == 42
    assert len(env.confirm.questions) == 1
    assert deck_url("old-deck") in env.confirm.questions[0]
    assert env.claim.calls == [("mbr", SEP, True)]  # AC-1.2: confirmed → may replace
    assert env.jobs.submitted == [
        pipeline.Run(run_id=42, report_key="mbr", month=SEP, template_id="tmpl", replace=True)
    ]


async def test_confirmation_required_passes_through_execute_tool(env: Env) -> None:
    """AC-3.6: a `confirm` that can't wait (MCP, modern era) raises ConfirmationRequired;
    execute_tool lets it out with the question instead of turning it into {"error"}."""
    env.use_db(FakeDB(latest_succeeded=EXISTING))
    asked: list[str] = []

    async def ask_later(question: str) -> bool:
        asked.append(question)
        raise tools.ConfirmationRequired(question)

    ctx = ToolContext(jobs=env.jobs, confirm=ask_later, today=lambda: TODAY)
    call = ToolCall("call_1", "generate_report", {**GEN, "regenerate": True})

    with pytest.raises(tools.ConfirmationRequired) as excinfo:
        await execute_tool(call, ctx)

    assert len(asked) == 1
    assert excinfo.value.question == asked[0]
    assert deck_url("old-deck") in excinfo.value.question
    assert env.claim.calls == []
    assert env.jobs.submitted == []


async def test_regenerate_without_existing_deck_does_not_confirm(env: Env) -> None:
    """AC-1.2: no deck on record (e.g. only an orphan from a failed run) → nothing to confirm,
    and the claim may replace, so the month isn't blocked forever."""
    result = await env.call("generate_report", {**GEN, "regenerate": True})
    assert result["status"] == "started"
    assert env.confirm.questions == []
    assert env.claim.calls == [("mbr", SEP, True)]
    assert [r.replace for r in env.jobs.submitted] == [True]


@pytest.mark.parametrize("arguments", [GEN, {**GEN, "regenerate": False}])
async def test_plain_request_claims_without_replace(env: Env, arguments: dict[str, Any]) -> None:
    """AC-1.2: regenerate=false (explicit or default) never lets the run trash a deck."""
    result = await env.call("generate_report", arguments)
    assert result["status"] == "started"
    assert env.confirm.questions == []
    assert env.claim.calls == [("mbr", SEP, False)]
    assert [r.replace for r in env.jobs.submitted] == [False]


async def test_generate_new_report_starts(env: Env) -> None:
    result = await env.call("generate_report", GEN)
    assert result["report_type"] == "mbr"
    assert result["month"] == "2026-09"
    assert result["status"] == "started"
    assert result["run_id"] == 42
    assert result["note"]
    assert env.confirm.questions == []
    assert env.claim.calls == [("mbr", SEP, False)]
    assert [r.run_id for r in env.jobs.submitted] == [42]


@pytest.mark.parametrize(
    ("regenerate", "existing"),
    [(False, None), (False, EXISTING), (True, None)],
)
async def test_confirm_only_when_regenerating_an_existing_deck(
    env: Env, regenerate: bool, existing: dict[str, Any] | None
) -> None:
    env.use_db(FakeDB(latest_succeeded=existing))
    await env.call("generate_report", {**GEN, "regenerate": regenerate})
    assert env.confirm.questions == []


async def test_generate_already_running(env: Env) -> None:
    env.claim.error = RuntimeError("A mbr report for 2026-09 is already running")
    result = await env.call("generate_report", GEN)
    assert set(result) == {"error"}
    assert "already running" in result["error"]
    assert env.jobs.submitted == []


async def test_generate_invalid_month_touches_nothing(env: Env) -> None:
    result = await env.call("generate_report", {"report_type": "mbr", "month": "2026-12"})
    assert "latest complete month is 2026-11" in result["error"]
    assert env.db.calls == []
    assert env.claim.calls == []
    assert env.jobs.submitted == []


# --- schemas ---------------------------------------------------------------------------


def _schema(name: str) -> dict[str, Any]:
    return next(s for s in TOOL_SCHEMAS if s["function"]["name"] == name)


def test_schema_names_match_handlers() -> None:
    names = [s["function"]["name"] for s in TOOL_SCHEMAS]
    assert len(names) == len(set(names))
    assert set(names) == set(HANDLERS)


def test_report_type_enum_matches_registry() -> None:
    for name in ("get_report_status", "generate_report"):
        props = _schema(name)["function"]["parameters"]["properties"]
        assert props["report_type"]["enum"] == sorted(REPORTS)


@pytest.mark.parametrize("name", list(HANDLERS))
def test_schema_parameters_match_handler_signature(name: str) -> None:
    params = _schema(name)["function"]["parameters"]
    signature = list(inspect.signature(HANDLERS[name]).parameters.values())[1:]  # skip ctx
    required = [p.name for p in signature if p.default is inspect.Parameter.empty]
    assert params["required"] == required
    assert set(params["properties"]) == {p.name for p in signature}
    assert params["additionalProperties"] is False


# --- _claim: re-check before replacing (regression: a deck nobody confirmed) -----------


class SequenceDB:
    """Replaces `_query` for generate_report: `latest_succeeded` answers in turn; an
    exception instance in the sequence is raised instead of returned."""

    def __init__(self, *answers: dict[str, Any] | Exception | None) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[Callable[..., Any], tuple[Any, ...]]] = []

    def __call__(self, fn: Callable[..., Any], *args: Any) -> Any:
        self.calls.append((fn, args))
        assert fn is db.latest_succeeded, f"unexpected db call {fn!r}"
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def deck(deck_id: str) -> dict[str, Any]:
    return {"id": 3, "deck_id": deck_id, "finished_at": FINISHED}


def use_sequence(env: Env, *answers: dict[str, Any] | Exception | None) -> SequenceDB:
    fake = SequenceDB(*answers)
    env.monkeypatch.setattr("agent.tools._query", fake)
    return fake


REGEN = {**GEN, "regenerate": True}


async def test_deck_appearing_before_claim_is_not_replaced(env: Env) -> None:
    """No deck when asked (so no confirmation), but another run finished one meanwhile."""
    fake = use_sequence(env, None, deck("new-deck"))
    result = await env.call("generate_report", REGEN)
    assert result["status"] == "started"
    assert env.confirm.questions == []
    assert env.claim.calls == [("mbr", SEP, True)]
    assert [r.replace for r in env.jobs.submitted] == [False]
    assert len(fake.calls) == 2


async def test_confirmed_deck_replaced_by_another_is_not_replaced(env: Env) -> None:
    use_sequence(env, deck("deck-x"), deck("deck-y"))
    result = await env.call("generate_report", REGEN)
    assert result["status"] == "started"
    assert len(env.confirm.questions) == 1
    assert deck_url("deck-x") in env.confirm.questions[0]
    assert [r.replace for r in env.jobs.submitted] == [False]


async def test_confirmed_deck_still_latest_is_replaced(env: Env) -> None:
    fake = use_sequence(env, deck("deck-x"), deck("deck-x"))
    result = await env.call("generate_report", REGEN)
    assert result["status"] == "started"
    assert len(env.confirm.questions) == 1
    assert env.jobs.submitted == [
        pipeline.Run(run_id=42, report_key="mbr", month=SEP, template_id="tmpl", replace=True)
    ]
    assert fake.calls == [(db.latest_succeeded, ("mbr", SEP))] * 2


async def test_no_deck_either_time_may_replace_orphan(env: Env) -> None:
    use_sequence(env, None, None)
    result = await env.call("generate_report", REGEN)
    assert result["status"] == "started"
    assert env.confirm.questions == []
    assert [r.replace for r in env.jobs.submitted] == [True]


@pytest.mark.parametrize("first", [None, deck("deck-x")])
async def test_failed_recheck_does_not_replace_and_still_starts(
    env: Env, caplog: pytest.LogCaptureFixture, first: dict[str, Any] | None
) -> None:
    """The run is claimed by then: the tool must not raise (the row would stay `running`
    with no job), it takes the safe side instead."""
    use_sequence(env, first, ConnectionError("db is down"))
    result = await env.call("generate_report", REGEN)
    assert result["status"] == "started"
    assert result["run_id"] == 42
    assert "error" not in result
    assert [r.replace for r in env.jobs.submitted] == [False]
    assert any("re-check before replacing failed" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("existing", [None, deck("deck-x")])
async def test_plain_request_does_not_recheck(env: Env, existing: dict[str, Any] | None) -> None:
    fake = use_sequence(env, existing)  # a second call would fail: the sequence is empty
    result = await env.call("generate_report", GEN)
    assert len(fake.calls) == 1
    if existing is None:
        assert result["status"] == "started"
        assert [r.replace for r in env.jobs.submitted] == [False]
    else:
        assert result["status"] == "exists"
        assert env.claim.calls == []
