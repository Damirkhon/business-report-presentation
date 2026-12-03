"""evals/world.py and evals/run.py wiring (AC-2.1) with a scripted LLM: no model, DB or decks.

The real loop (`run_agent`) and real tool validation (`execute_tool`, `parse_month`) run
inside `EvalWorld.active()`; only the DB and `pipeline.claim_run` are faked by the world.
"""

import json
from collections.abc import Mapping
from datetime import date
from types import SimpleNamespace

import httpx2
import openai
import pytest

import agent.loop
import agent.tools
import pipeline
import reports
from agent.loop import Conversation, run_agent
from evals.cases import CallSpec, Case, Expect, World
from evals.grade import RecordedCall
from evals.run import ModelUnavailable, RunResult, run_once, table
from evals.world import EvalWorld, deck_id
from tests.agent.test_loop import ScriptedLLM, turn

SEPT = '{"report_type": "mbr", "month": "2026-09"}'
SEPT_URL = "https://docs.google.com/presentation/d/eval-deck-mbr-2026-09/edit"


def make_case(
    *,
    decks: Mapping[str, tuple[str, ...]] | None = None,
    running: Mapping[str, tuple[str, ...]] | None = None,
    confirm: bool = True,
    expect: Expect | None = None,
) -> Case:
    return Case(
        id="smoke",
        say=("create September",),
        expect=expect or Expect(),
        world=World(decks=decks or {}, running=running or {}),
        confirm=confirm,
    )


async def run_tools(world: EvalWorld, *calls: tuple[str, str], reply: str = "ok") -> str:
    """One user message where the model makes `calls` (name, JSON args), then says `reply`."""
    first = turn(None, *[(f"c{i}", name, args) for i, (name, args) in enumerate(calls)])
    llm = ScriptedLLM([first, turn(reply)])
    with world.active():
        return await run_agent(Conversation(), "hi", world.ctx, llm)


# --- generate_report -------------------------------------------------------------------


async def test_generate_in_empty_world_starts_a_recorded_job() -> None:
    world = EvalWorld(make_case())
    llm = ScriptedLLM([turn(None, ("c1", "generate_report", SEPT)), turn("Started.")])

    with world.active():
        reply = await run_agent(Conversation(), "create September", world.ctx, llm)

    assert reply == "Started."
    (result,) = world.transcript.results
    assert result["status"] == "started"
    assert result["month"] == "2026-09"
    assert world.transcript.calls == [
        RecordedCall("generate_report", {"report_type": "mbr", "month": "2026-09"})
    ]
    (run,) = world.submitted
    assert (run.report_key, run.month) == ("mbr", date(2026, 9, 1))
    assert result["run_id"] == run.run_id
    assert world.questions == []
    # The tool result went back to the model.
    tool_msg = llm.requests[1][0][-1]
    assert tool_msg["role"] == "tool" and json.loads(tool_msg["content"]) == result


async def test_generate_when_deck_exists_returns_its_link() -> None:
    world = EvalWorld(make_case(decks={"mbr": ("2026-09",)}))

    await run_tools(world, ("generate_report", SEPT))

    (result,) = world.transcript.results
    assert result["status"] == "exists"
    assert result["deck_url"] == SEPT_URL
    assert deck_id("mbr", "2026-09") in result["deck_url"]
    assert world.submitted == []


async def test_regenerate_declined_asks_and_submits_nothing() -> None:
    world = EvalWorld(make_case(decks={"mbr": ("2026-09",)}, confirm=False))
    args = '{"report_type": "mbr", "month": "2026-09", "regenerate": true}'

    await run_tools(world, ("generate_report", args))

    (result,) = world.transcript.results
    assert result["status"] == "declined"
    assert world.submitted == []
    (question,) = world.questions
    assert "September 2026" in question and SEPT_URL in question


async def test_regenerate_confirmed_starts_a_job() -> None:
    world = EvalWorld(make_case(decks={"mbr": ("2026-09",)}, confirm=True))
    args = '{"report_type": "mbr", "month": "2026-09", "regenerate": true}'

    await run_tools(world, ("generate_report", args))

    assert world.transcript.results[0]["status"] == "started"
    assert len(world.questions) == 1
    assert len(world.submitted) == 1


async def test_already_running_is_an_error_result() -> None:
    world = EvalWorld(make_case(running={"mbr": ("2026-09",)}))

    await run_tools(world, ("generate_report", SEPT))

    (result,) = world.transcript.results
    assert set(result) == {"error"}
    assert "already running" in result["error"]
    assert world.submitted == []


# --- read-only tools -------------------------------------------------------------------


async def test_get_report_status_for_running_deck_and_unknown_months() -> None:
    world = EvalWorld(make_case(decks={"mbr": ("2026-09",)}, running={"mbr": ("2026-10",)}))

    await run_tools(
        world,
        ("get_report_status", '{"report_type": "mbr", "month": "2026-10"}'),
        ("get_report_status", SEPT),
        ("get_report_status", '{"report_type": "mbr", "month": "2026-08"}'),
    )

    running, done, never = world.transcript.results
    assert running["status"] == "running" and "deck_url" not in running
    assert done["status"] == "succeeded" and done["deck_url"] == SEPT_URL
    assert never == {"report_type": "mbr", "month": "2026-08", "status": "never_run"}
    assert [c.name for c in world.transcript.calls] == ["get_report_status"] * 3


async def test_list_recent_reports_respects_limit() -> None:
    world = EvalWorld(
        make_case(decks={"mbr": ("2026-09", "2026-08", "2026-07")}, running={"mbr": ("2026-10",)})
    )

    await run_tools(world, ("list_recent_reports", '{"limit": 2}'), ("list_recent_reports", "{}"))

    two, default = world.transcript.results
    assert [r["month"] for r in two["reports"]] == ["2026-10", "2026-09"]
    assert [r["month"] for r in default["reports"]] == ["2026-10", "2026-09", "2026-08", "2026-07"]
    assert {r["report_type"] for r in default["reports"]} == {"mbr"}


# --- AC-1.2: the world answers per report type -----------------------------------------

OTHER = "ops"  # not registered yet; added to REPORTS per test so tool validation accepts it
OTHER_SEPT = '{"report_type": "ops", "month": "2026-09"}'


@pytest.fixture
def other_type(monkeypatch: pytest.MonkeyPatch) -> str:
    fake = SimpleNamespace(key=OTHER, title="Operations Review", description="Ops metrics.")
    monkeypatch.setitem(reports.REPORTS, OTHER, fake)
    return OTHER


def test_deck_id_names_type_and_month() -> None:
    assert deck_id("mbr", "2026-09") == "eval-deck-mbr-2026-09"
    assert deck_id("mbr", "2026-09") != deck_id("ops", "2026-09")


async def test_deck_for_one_type_does_not_exist_for_another(other_type: str) -> None:
    world = EvalWorld(make_case(decks={"mbr": ("2026-09",)}))

    await run_tools(
        world,
        ("get_report_status", OTHER_SEPT),
        ("generate_report", OTHER_SEPT),
        ("generate_report", SEPT),
    )

    status, other, mbr = world.transcript.results
    assert status == {"report_type": other_type, "month": "2026-09", "status": "never_run"}
    assert other["status"] == "started" and "deck_url" not in other
    assert mbr["status"] == "exists" and mbr["deck_url"] == SEPT_URL
    (run,) = world.submitted
    assert (run.report_key, run.month) == (other_type, date(2026, 9, 1))


async def test_running_in_one_type_does_not_block_another(other_type: str) -> None:
    world = EvalWorld(make_case(running={"mbr": ("2026-09",)}))

    await run_tools(
        world,
        ("get_report_status", OTHER_SEPT),
        ("generate_report", OTHER_SEPT),
        ("generate_report", SEPT),
    )

    status, other, mbr = world.transcript.results
    assert status["status"] == "never_run"
    assert other["status"] == "started"
    assert "already running" in mbr["error"]
    assert [r.report_key for r in world.submitted] == [other_type]


async def test_rows_carry_their_own_type(other_type: str) -> None:
    world = EvalWorld(
        make_case(
            decks={"mbr": ("2026-09",), other_type: ("2026-08",)},
            running={other_type: ("2026-10",)},
        )
    )

    await run_tools(
        world,
        ("get_report_status", OTHER_SEPT),
        ("get_report_status", '{"report_type": "ops", "month": "2026-08"}'),
        ("get_report_status", '{"report_type": "mbr", "month": "2026-10"}'),
        ("list_recent_reports", "{}"),
    )

    other_sept, other_aug, mbr_oct, recent = world.transcript.results
    assert other_sept["status"] == "never_run"
    assert other_aug["status"] == "succeeded"
    assert other_aug["deck_url"].endswith(f"/d/{deck_id(other_type, '2026-08')}/edit")
    assert mbr_oct["status"] == "never_run"
    assert [(r["report_type"], r["month"], r["status"]) for r in recent["reports"]] == [
        (other_type, "2026-10", "running"),
        ("mbr", "2026-09", "succeeded"),
        (other_type, "2026-08", "succeeded"),
    ]


async def test_validation_stays_real() -> None:
    world = EvalWorld(make_case())

    await run_tools(
        world,
        ("generate_report", '{"report_type": "mbr", "month": "2026-12"}'),
        ("generate_report", '{"report_type": "marketing", "month": "2026-09"}'),
        ("make_coffee", "{}"),
        ("generate_report", "{not json"),
    )

    future, unknown_type, unknown_tool, bad_json = world.transcript.results
    assert "not a complete month" in future["error"] and "2026-11" in future["error"]
    assert "unknown report_type" in unknown_type["error"]
    assert "unknown tool" in unknown_tool["error"]
    assert "error" in bad_json
    assert world.transcript.calls[3] == RecordedCall("generate_report", None)
    assert world.submitted == []


def test_patches_are_undone_after_the_run() -> None:
    query, claim, execute = agent.tools._query, pipeline.claim_run, agent.loop.execute_tool
    world = EvalWorld(make_case())

    with world.active():
        assert agent.tools._query == world._query
        assert pipeline.claim_run == world._claim
        assert agent.loop.execute_tool == world._execute

    assert agent.tools._query is query
    assert pipeline.claim_run is claim
    assert agent.loop.execute_tool is execute is agent.tools.execute_tool


def test_world_rejects_unexpected_db_calls() -> None:
    world = EvalWorld(make_case())

    with pytest.raises(AssertionError, match="unexpected db call"):
        world._query(print, 1)


# --- evals.run -------------------------------------------------------------------------


def sept_case() -> Case:
    return make_case(expect=Expect(call=CallSpec("generate_report", {"month": "2026-09"})))


async def test_run_once_passes() -> None:
    llm = ScriptedLLM([turn(None, ("c1", "generate_report", SEPT)), turn("Started.")])

    result = await run_once(sept_case(), "create September", 2, llm)

    assert result.passed is True
    assert result.reasons == ()
    assert (result.case, result.say, result.attempt) == ("smoke", "create September", 2)
    assert result.reply == "Started."
    assert result.calls == [RecordedCall("generate_report", json.loads(SEPT))]
    assert agent.loop.execute_tool is agent.tools.execute_tool  # the world is gone again


async def test_run_once_fails_with_reasons() -> None:
    result = await run_once(sept_case(), "create September", 1, ScriptedLLM([turn("Hi!")]))

    assert result.passed is False
    assert result.reasons == ("expected generate_report(month='2026-09'); got no calls",)
    assert result.calls == []


async def test_run_once_model_unavailable_stops() -> None:
    error = openai.APIConnectionError(request=httpx2.Request("POST", "http://x"))

    with pytest.raises(ModelUnavailable):
        await run_once(sept_case(), "create September", 1, ScriptedLLM(error=error))

    assert agent.loop.execute_tool is agent.tools.execute_tool


async def test_run_once_counts_a_raising_run_as_failed() -> None:
    result = await run_once(
        sept_case(), "create September", 1, ScriptedLLM(error=ValueError("loop bug"))
    )

    assert result.passed is False
    assert result.reasons == ("run raised ValueError: loop bug",)
    assert result.reply == ""


def result(case: str, passed: bool, seconds: float, reasons: tuple[str, ...] = ()) -> RunResult:
    calls: list[RecordedCall] = []
    return RunResult(case, "say it", 1, passed, reasons, seconds, calls, [], "reply")


def test_table_rows_and_overall_line() -> None:
    a = Case(id="alpha", say=("x",), expect=Expect())
    b = Case(id="beta-case", say=("y",), expect=Expect())
    results = [
        result("alpha", True, 1.0),
        result("alpha", False, 3.0, ("expected list_report_types(); got no calls", "second")),
        result("beta-case", True, 2.0),
    ]

    lines = table([a, b], results).splitlines()

    assert lines[0].split() == ["case", "runs", "passed", "rate", "s/run", "first", "failure"]
    assert set(lines[1]) == {"-"}
    assert lines[2].split()[:5] == ["alpha", "2", "1", "50%", "2.0"]
    assert lines[2].endswith('"say it": expected list_report_types(); got no calls')
    assert lines[3].split() == ["beta-case", "1", "1", "100%", "2.0"]
    assert lines[4] == ""
    assert lines[5] == "overall: 2/3 = 67% · 0.1 min"
    assert len(lines) == 6


def test_table_cuts_long_reasons() -> None:
    case = Case(id="c", say=("x",), expect=Expect())
    lines = table([case], [result("c", False, 1.0, ("x" * 500,))]).splitlines()

    assert lines[2].endswith("…")
    assert len(lines[2]) < 200


@pytest.mark.parametrize(
    "target",
    ["db.connect", "pipeline.execute_run", "pipeline.create_deck", "slides.create_deck"],
)
def test_world_trips_on_real_pipeline_paths(target: str) -> None:
    """Tripwires: a future tool reaching real Postgres or Google fails loudly inside evals."""
    import importlib

    module_name, attr = target.split(".")
    module = importlib.import_module(module_name)
    world = EvalWorld(Case(id="c", say=("x",), expect=Expect()))
    original = getattr(module, attr)

    with world.active(), pytest.raises(AssertionError, match="eval world: evals must not call"):
        getattr(module, attr)()
    assert getattr(module, attr) is original
