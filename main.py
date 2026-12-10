import sys
from datetime import date

import obs
from pipeline import run_report
from reports import REPORTS
from slides import deck_url


def main(argv: list[str]) -> None:
    if len(argv) != 3:
        types = ", ".join(sorted(REPORTS))
        sys.exit(f"Usage: python main.py <report_type> <YYYY-MM-01>\nReport types: {types}")
    deck_id = run_report(argv[1], date.fromisoformat(argv[2]))
    print(f"Deck ready: {deck_url(deck_id)}")


if __name__ == "__main__":
    obs.setup_logging("batch", stderr=True)
    main(sys.argv)
