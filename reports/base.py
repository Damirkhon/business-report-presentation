from datetime import date
from typing import Any, Protocol

from insights import Insights


class ReportType(Protocol):
    key: str  # short id used by CLI, DB and agent, e.g. "mbr"
    title: str  # shown on the deck, e.g. "Business Review"
    description: str  # the agent reads this to pick the right report
    template_env: str  # env var holding this report's Slides template ID
    llm_guidance: str  # report-specific rules added to the insights prompt

    def build(self, month: date) -> Any:
        """Query and compute everything. Returns a frozen dataclass."""

    def facts_for_llm(self, report: Any) -> dict:
        """Pre-formatted figures. The LLM may only use these numbers."""

    def placeholder_values(self, report: Any, insights: Insights) -> dict[str, str]:
        """Every {{placeholder}} in this report's template, as strings."""
