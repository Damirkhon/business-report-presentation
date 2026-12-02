import json
from decimal import Decimal

import pytest

import insights
from insights import Insights, NeedsReview, check_numbers, generate_insights, numbers_in

FACTS = {
    "month": "October 2026",
    "revenue": "125,000.00",
    "revenue_change_vs_previous_month": "+25.0%",
    "orders": "1,500",
    "top_categories": [{"category": "Jeans", "revenue": "30,000.00", "change": "+10.0%"}],
}


def make(headline: str, *items: str, recommendation: str = "Keep going") -> Insights:
    return Insights(
        headline=headline,
        insights=list(items) or ["a", "b", "c"],
        recommendation=recommendation,
    )


def as_json(ins: Insights) -> str:
    return ins.model_dump_json()


GOOD = make("Revenue grew 25.0% to 125,000.00", "Orders: 1,500", "Jeans 30,000.00", "+10.0%")
INVENTED = make("Revenue grew 31.4%", "a", "b", "c")


# --- numbers_in -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", set()),
        ("no numbers here", set()),
        ("revenue 125,000.00 up +25.0%", {Decimal("125000.00"), Decimal("25.0")}),
        ("1,500 orders in 2026", {Decimal(1500), Decimal(2026)}),
        ("3 and 3.0", {Decimal(3)}),  # Decimal equality: 3 == 3.0
    ],
)
def test_numbers_in(text: str, expected: set[Decimal]) -> None:
    assert numbers_in(text) == expected


def test_numbers_in_ignores_sign() -> None:
    assert numbers_in("-6.3%") == {Decimal("6.3")}


# --- check_numbers ----------------------------------------------------------------------


def test_check_numbers_accepts_copied_numbers() -> None:
    assert check_numbers(GOOD, FACTS, 2026) == set()


def test_check_numbers_accepts_the_year() -> None:
    ins = make("In 2026 revenue was 125,000.00", "a", "b", "c")
    facts = {k: v for k, v in FACTS.items() if k != "month"}  # year not in facts
    assert check_numbers(ins, facts, 2026) == set()


def test_check_numbers_rejects_invented_numbers() -> None:
    ins = make(
        "Revenue grew 31.4%", "a 7 b", "c", "d", recommendation="Spend 10,000 on ads; 125,000.00"
    )
    assert check_numbers(ins, FACTS, 2026) == {Decimal("31.4"), Decimal(7), Decimal(10000)}


def test_check_numbers_rejects_other_year() -> None:
    ins = make("Best since 2019", "a", "b", "c")
    assert check_numbers(ins, FACTS, 2026) == {Decimal(2019)}


# --- generate_insights ------------------------------------------------------------------


class ScriptedLLM:
    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.calls: list[list[dict]] = []

    def __call__(self, messages: list[dict]) -> str:
        self.calls.append([dict(m) for m in messages])
        return self.replies.pop(0)


def test_generate_insights_first_try(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = ScriptedLLM([as_json(GOOD)])
    monkeypatch.setattr(insights, "call_llm", llm)

    result = generate_insights(FACTS, "Business Review", "- extra rule", 2026)

    assert result == GOOD
    [messages] = llm.calls
    assert messages[0]["role"] == "system"
    assert "Business Review" in messages[0]["content"]
    assert "- extra rule" in messages[0]["content"]
    assert messages[1] == {"role": "user", "content": "Facts:\n" + json.dumps(FACTS, indent=2)}


def test_generate_insights_retries_with_feedback_on_invented_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    llm = ScriptedLLM([as_json(INVENTED), as_json(GOOD)])
    monkeypatch.setattr(insights, "call_llm", llm)

    assert generate_insights(FACTS, "T", "", 2026) == GOOD

    retry = llm.calls[1]
    assert retry[-2] == {"role": "assistant", "content": as_json(INVENTED)}
    assert retry[-1]["role"] == "user"
    assert "31.4" in retry[-1]["content"]


def test_generate_insights_retries_on_schema_error(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = ScriptedLLM(['{"headline": "x"}', as_json(GOOD)])
    monkeypatch.setattr(insights, "call_llm", llm)

    assert generate_insights(FACTS, "T", "", 2026) == GOOD
    assert "did not match the schema" in llm.calls[1][-1]["content"]


@pytest.mark.parametrize(
    "replies",
    [
        [as_json(INVENTED), as_json(INVENTED)],
        ["not json", "still not json"],
        [as_json(INVENTED), "not json"],
    ],
)
def test_generate_insights_needs_review_after_max_attempts(
    monkeypatch: pytest.MonkeyPatch, replies: list[str]
) -> None:
    llm = ScriptedLLM(replies)
    monkeypatch.setattr(insights, "call_llm", llm)

    with pytest.raises(NeedsReview):
        generate_insights(FACTS, "T", "", 2026)
    assert len(llm.calls) == insights.MAX_ATTEMPTS
