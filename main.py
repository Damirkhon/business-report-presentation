import logging
import sys
from datetime import date

from pipeline import run_report
from reports import REPORTS


def main(argv: list[str]) -> None:
    if len(argv) != 3:
        types = ", ".join(sorted(REPORTS))
        sys.exit(f"Usage: python main.py <report_type> <YYYY-MM-01>\nReport types: {types}")
    deck_id = run_report(argv[1], date.fromisoformat(argv[2]))
    print(f"Deck ready: https://docs.google.com/presentation/d/{deck_id}/edit")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    main(sys.argv)
