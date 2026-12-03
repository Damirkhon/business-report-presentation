from reports.base import ReportType
from reports.mbr import MonthlyBusinessReview
from reports.ops import OperationsReview

_ALL: list[ReportType] = [MonthlyBusinessReview(), OperationsReview()]
REPORTS: dict[str, ReportType] = {r.key: r for r in _ALL}


def get_report(key: str) -> ReportType:
    try:
        return REPORTS[key]
    except KeyError:
        available = ", ".join(sorted(REPORTS))
        raise ValueError(f"Unknown report type {key!r}. Available: {available}") from None
