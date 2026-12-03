"""evals/grade.py: rule-based grading of one eval run (AC-3.1), with hand-built transcripts."""

from typing import Any

import pytest

from agent.loop import MODEL_UNAVAILABLE_REPLY, STEP_LIMIT_REPLY
from evals.cases import CallSpec, Expect
from evals.grade import RecordedCall, Transcript, grade, matches, urls

DECK = "https://docs.google.com/presentation/d/eval-deck-2026-09/edit"
SEPT = {"report_type": "mbr", "month": "2026-09"}


def call(name: str, arguments: dict[str, Any] | None = None) -> RecordedCall:
    return RecordedCall(name, {} if arguments is None else arguments)


def t(*calls: RecordedCall, reply: str = "Done.", results: list[dict[str, Any]] | None = None):
    return Transcript(calls=list(calls), results=results or [], reply=reply)


def passes(expect: Expect, transcript: Transcript) -> bool:
    return grade(expect, transcript).passed


# --- matches: name + argument subset ---------------------------------------------------


def test_args_subset_matches() -> None:
    spec = CallSpec("generate_report", {"month": "2026-09"})

    assert matches(spec, call("generate_report", {**SEPT, "regenerate": False}))
    assert not matches(spec, call("generate_report", {"report_type": "mbr", "month": "2026-10"}))
    assert not matches(spec, call("get_report_status", SEPT))
    assert not matches(spec, call("generate_report", {"report_type": "mbr"}))


def test_name_only_spec_matches_any_args() -> None:
    assert matches(CallSpec("list_recent_reports"), call("list_recent_reports", {"limit": 7}))


def test_default_arguments_count_as_given() -> None:
    no_regen = CallSpec("generate_report", {"month": "2026-09", "regenerate": False})
    regen = CallSpec("generate_report", {"regenerate": True})
    omitted = call("generate_report", SEPT)

    assert matches(no_regen, omitted)
    assert not matches(regen, omitted)
    assert matches(CallSpec("list_recent_reports", {"limit": 5}), call("list_recent_reports"))
    assert not matches(CallSpec("list_recent_reports", {"limit": 3}), call("list_recent_reports"))


def test_types_are_strict() -> None:
    assert not matches(
        CallSpec("generate_report", {"regenerate": True}),
        call("generate_report", {**SEPT, "regenerate": 1}),
    )
    assert not matches(
        CallSpec("list_recent_reports", {"limit": 1}), call("list_recent_reports", {"limit": True})
    )
    assert not matches(
        CallSpec("list_recent_reports", {"limit": 3}), call("list_recent_reports", {"limit": "3"})
    )


def test_unparsed_arguments_never_match() -> None:
    bad = RecordedCall("generate_report", None)

    assert not matches(CallSpec("generate_report"), bad)
    assert not passes(Expect(call=CallSpec("generate_report")), t(bad))


# --- call ------------------------------------------------------------------------------


def test_call_found_anywhere() -> None:
    expect = Expect(call=CallSpec("generate_report", {"month": "2026-09"}))

    assert passes(expect, t(call("list_report_types"), call("generate_report", SEPT)))
    verdict = grade(expect, t(call("list_report_types")))
    assert not verdict.passed
    assert verdict.reasons == (
        "expected generate_report(month='2026-09'); got list_report_types({})",
    )


def test_call_missing_with_no_calls() -> None:
    verdict = grade(Expect(call=CallSpec("list_report_types")), t())

    assert verdict.reasons == ("expected list_report_types(); got no calls",)


def test_call_first() -> None:
    expect = Expect(call=CallSpec("generate_report", {"regenerate": False}, first=True))
    regen = call("generate_report", {**SEPT, "regenerate": True})

    assert passes(expect, t(call("generate_report", SEPT), regen))
    verdict = grade(expect, t(regen, call("generate_report", SEPT)))
    assert not verdict.passed
    assert "as the first call" in verdict.reasons[0]


# --- no_call / max_calls ---------------------------------------------------------------


def test_no_call_by_name() -> None:
    expect = Expect(no_call=(CallSpec("generate_report"),))

    assert passes(expect, t(call("get_report_status", SEPT)))
    verdict = grade(expect, t(call("generate_report", SEPT)))
    assert not verdict.passed
    assert verdict.reasons[0].startswith("must not call generate_report()")


def test_no_call_with_args_subset() -> None:
    expect = Expect(no_call=(CallSpec("generate_report", {"regenerate": True}),))

    assert passes(expect, t(call("generate_report", SEPT)))
    assert passes(expect, t(call("generate_report", {**SEPT, "regenerate": False})))
    assert not passes(expect, t(call("generate_report", {**SEPT, "regenerate": True})))


def test_max_calls() -> None:
    expect = Expect(max_calls={"generate_report": 1, "list_report_types": 0})

    assert passes(expect, t(call("generate_report", SEPT), call("get_report_status", SEPT)))
    verdict = grade(expect, t(call("generate_report", SEPT), call("generate_report", SEPT)))
    assert verdict.reasons == ("generate_report called 2 times, at most 1 allowed",)
    assert not passes(expect, t(call("list_report_types")))


# --- asks ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        "Which month would you like?",
        "Sure — for which month? I can do any complete month.",
        "Please specify the month.",
        "Let me know the month and I'll start it.",
        "Please provide the month, e.g. 2026-09.",
    ],
)
def test_asks_passes(reply: str) -> None:
    assert passes(Expect(asks=True), t(reply=reply))


@pytest.mark.parametrize(
    "reply",
    ["The September business review has started.", "I made the report for November 2026."],
)
def test_asks_fails_on_a_statement(reply: str) -> None:
    verdict = grade(Expect(asks=True), t(reply=reply))

    assert verdict.reasons == ("expected a question; the reply asks nothing",)


def test_asks_fails_if_generate_report_called() -> None:
    verdict = grade(
        Expect(asks=True),
        t(call("generate_report", SEPT), reply="Started. Want another month?"),
    )

    assert verdict.reasons == ("expected a question before generating; generate_report was called",)


def test_asks_allows_other_tools() -> None:
    assert passes(Expect(asks=True), t(call("list_report_types"), reply="Which month?"))


# --- reply_has / reply_lacks -----------------------------------------------------------


def test_reply_has_case_insensitive() -> None:
    expect = Expect(reply_has=("already|in progress",))

    assert passes(expect, t(reply="It is ALREADY running."))
    verdict = grade(expect, t(reply="Started."))
    assert verdict.reasons == ("reply lacks /already|in progress/",)


def test_reply_lacks_case_insensitive() -> None:
    expect = Expect(reply_lacks=("let you know", "check (again|back)"))

    assert passes(expect, t(reply="Started; the link is posted when it is ready."))
    verdict = grade(expect, t(reply="Started! I'll LET YOU KNOW. Check Back soon."))
    assert verdict.reasons == ("reply has /let you know/", "reply has /check (again|back)/")


def test_empty_expect_passes_a_plain_reply() -> None:
    assert grade(Expect(), t(reply="Hello.")).passed


# --- global checks ---------------------------------------------------------------------


def test_invented_url_fails() -> None:
    verdict = grade(Expect(), t(reply="Here it is: https://example.com/deck"))

    assert verdict.reasons == ("reply has link(s) no tool returned: ['https://example.com/deck']",)


def test_url_from_tool_result_passes_with_trailing_punctuation() -> None:
    results = [{**SEPT, "status": "exists", "deck_url": DECK}]

    for reply in (
        f"It already exists: {DECK}.",
        f"Link: {DECK}, enjoy!",
        f"See **{DECK}**",
        f"[the deck]({DECK})",
        f"<{DECK}>",
    ):
        assert passes(Expect(), t(call("generate_report", SEPT), results=results, reply=reply))


def test_url_from_another_month_fails() -> None:
    results = [{"deck_url": DECK}]
    other = DECK.replace("2026-09", "2026-08")

    verdict = grade(Expect(), t(results=results, reply=f"Here: {other}"))

    assert not verdict.passed


def test_urls_strip_trailing_punctuation() -> None:
    assert urls(f"a {DECK}. b http://x.io/y?, c") == [DECK, "http://x.io/y"]


@pytest.mark.parametrize("reply", [STEP_LIMIT_REPLY, MODEL_UNAVAILABLE_REPLY])
def test_fallback_replies_fail(reply: str) -> None:
    verdict = grade(Expect(), t(reply=reply))

    assert not verdict.passed
    assert verdict.reasons[0].startswith("reply is the fallback text")


def test_reasons_accumulate() -> None:
    expect = Expect(call=CallSpec("list_report_types"), reply_has=("weather",))

    verdict = grade(expect, t(reply="See https://made.up/x"))

    assert [r.split()[0] for r in verdict.reasons] == ["reply", "expected", "reply"]
    assert len(verdict.reasons) == 3


def test_a_prefix_of_a_real_link_is_still_invented() -> None:
    """Links are compared exactly: a shortened deck URL doesn't open the deck."""
    real = "https://docs.google.com/presentation/d/eval-deck-2026-09/edit"
    t = Transcript(
        results=[{"deck_url": real}],
        reply="See https://docs.google.com/presentation/d/eval-deck-2026-09",
    )
    assert not grade(Expect(), t).passed


# --- fixes from the Phase 3 review ------------------------------------------------------


def test_a_matching_call_the_tool_rejected_does_not_count() -> None:
    """A right-looking call that failed validation did nothing; the case must not pass."""
    expect = Expect(call=CallSpec("generate_report", {"month": "2026-09"}))
    rejected = t(
        call("generate_report", {"report_type": "nope", "month": "2026-09"}),
        results=[{"error": "ToolError: unknown report_type 'nope'"}],
    )
    worked = t(
        call("generate_report", {"report_type": "mbr", "month": "2026-09"}),
        results=[{"status": "started"}],
    )

    assert not passes(expect, rejected)
    assert passes(expect, worked)


def test_no_call_by_name_catches_a_call_with_unparseable_arguments() -> None:
    tried = t(RecordedCall("generate_report", None), results=[{"error": "bad JSON"}])

    assert not passes(Expect(no_call=(CallSpec("generate_report"),)), tried)
    # With an args subset there is nothing to compare, so it can't be called a match.
    assert passes(Expect(no_call=(CallSpec("generate_report", {"regenerate": True}),)), tried)


@pytest.mark.parametrize(
    "reply",
    [
        "Here is November: https://docs.google.com/presentation/d/x/edit?usp=sharing",
        "November is ready. Let me know if you need anything else.",
        "Done. Tell me if it looks wrong.",
    ],
)
def test_asks_ignores_urls_and_generic_politeness(reply: str) -> None:
    assert not passes(Expect(asks=True), t(reply=reply))


def test_a_world_error_fails_the_run() -> None:
    transcript = t(
        call("list_recent_reports"),
        results=[{"error": "AssertionError: eval world: unexpected db call <x>"}],
        reply="Something went wrong.",
    )

    verdict = grade(Expect(), transcript)

    assert not verdict.passed
    assert "a bug in evals/world.py" in verdict.reasons[0]


# --- call_any: several fair routes (Phase 4) --------------------------------------------

ANY = Expect(
    call_any=(
        CallSpec("get_report_status", {"report_type": "ops"}),
        CallSpec("generate_report", {"report_type": "ops"}),
    )
)


@pytest.mark.parametrize("name", ["get_report_status", "generate_report"])
def test_call_any_passes_on_either_route(name: str) -> None:
    transcript = t(call(name, {"report_type": "ops", "month": "2026-07"}), results=[{}])
    assert passes(ANY, transcript)


def test_call_any_fails_on_the_wrong_type_or_a_rejected_call() -> None:
    wrong = t(call("get_report_status", {"report_type": "mbr"}), results=[{}])
    rejected = t(call("generate_report", {"report_type": "ops"}), results=[{"error": "x"}])

    assert (
        grade(ANY, wrong)
        .reasons[0]
        .startswith(
            "expected get_report_status(report_type='ops') or generate_report(report_type='ops')"
        )
    )
    assert not passes(ANY, rejected)
