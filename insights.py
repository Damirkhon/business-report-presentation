import json
import logging
import os
import re
from decimal import Decimal

import requests
from pydantic import BaseModel, Field, ValidationError

log = logging.getLogger(__name__)

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434/api/chat")
MODEL = "qwen3.5:4b"
MAX_ATTEMPTS = 2

BASE_PROMPT = """You are a business analyst writing the insights slide of a \
management presentation: {title}.
Rules:
- Use ONLY the figures in the facts provided. Copy numbers exactly as written.
- Never calculate, round, or invent new numbers.
- Explain what drove the results, not just what they were.
- Each insight is one sentence of at most 25 words.
- The recommendation is one concrete action supported by the facts.
{guidance}"""


class NeedsReview(Exception):
    """LLM output failed validation; a human should review it."""


class Insights(BaseModel):
    headline: str = Field(max_length=120)
    insights: list[str] = Field(min_length=3, max_length=3)
    recommendation: str


NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


def numbers_in(text: str) -> set[Decimal]:
    return {Decimal(n.replace(",", "")) for n in NUMBER.findall(text)}


def check_numbers(insights: Insights, facts: dict, year: int) -> set[Decimal]:
    """Return numbers the model used that don't appear in the facts."""
    allowed = numbers_in(json.dumps(facts)) | {Decimal(year)}
    text = " ".join([insights.headline, *insights.insights, insights.recommendation])
    return numbers_in(text) - allowed


def call_llm(messages: list[dict]) -> str:
    response = requests.post(
        OLLAMA_URL,
        json={
            "model": MODEL,
            "messages": messages,
            "format": Insights.model_json_schema(),
            "stream": False,
            "think": False,
            "options": {"temperature": 0},
        },
        timeout=300,
    )
    response.raise_for_status()
    return response.json()["message"]["content"]


def generate_insights(facts: dict, title: str, guidance: str, year: int) -> Insights:
    messages = [
        {"role": "system", "content": BASE_PROMPT.format(title=title, guidance=guidance)},
        {"role": "user", "content": "Facts:\n" + json.dumps(facts, indent=2)},
    ]

    for attempt in range(1, MAX_ATTEMPTS + 1):
        raw = call_llm(messages)
        try:
            insights = Insights.model_validate_json(raw)
        except ValidationError as e:
            feedback = f"Your output did not match the schema: {e}"
        else:
            invented = check_numbers(insights, facts, year)
            if not invented:
                return insights
            feedback = (
                f"These numbers are not in the facts: {sorted(invented)}. "
                "Rewrite using only numbers copied exactly from the facts."
            )
        log.warning("Attempt %d rejected: %s", attempt, feedback)
        messages += [
            {"role": "assistant", "content": raw},
            {"role": "user", "content": feedback},
        ]

    raise NeedsReview("LLM output failed validation; needs human review")


if __name__ == "__main__":
    from datetime import date

    from reports import get_report

    report_type = get_report("mbr")
    month = date(2026, 10, 1)
    report = report_type.build(month)
    result = generate_insights(
        report_type.facts_for_llm(report),
        report_type.title,
        report_type.llm_guidance,
        month.year,
    )
    print(result.model_dump_json(indent=2))
