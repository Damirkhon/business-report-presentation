import os
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import google.auth
from google.auth.transport.requests import AuthorizedSession

SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]


def read_targets(sheet_id: str, range_: str = "targets!A2:B") -> dict[date, Decimal]:
    """Read monthly revenue targets. Raises on bad rows instead of skipping them."""
    creds, _ = google.auth.default(scopes=SCOPES)
    session = AuthorizedSession(creds)

    url = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{quote(range_)}"
    response = session.get(url, timeout=30)
    response.raise_for_status()
    rows = response.json().get("values", [])

    targets: dict[date, Decimal] = {}
    for line_no, row in enumerate(rows, start=2):
        if len(row) < 2:
            raise ValueError(f"Row {line_no}: expected month and target, got {row}")
        try:
            month = date.fromisoformat(row[0].strip())
            target = Decimal(row[1].replace(",", "").strip())
        except (ValueError, InvalidOperation) as e:
            raise ValueError(f"Row {line_no}: invalid value {row}") from e
        if month.day != 1:
            raise ValueError(f"Row {line_no}: month must be the 1st, got {month}")
        if month in targets:
            raise ValueError(f"Row {line_no}: duplicate month {month}")
        targets[month] = target

    return targets


if __name__ == "__main__":
    SHEET_ID = os.environ["SHEET_ID"]
    for month, target in sorted(read_targets(SHEET_ID).items()):
        print(month, target)
