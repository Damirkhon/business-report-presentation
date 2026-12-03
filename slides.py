import json
import logging
from datetime import date
from typing import Any

import google.auth
from google.auth.transport.requests import AuthorizedSession

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/presentations",
    "https://www.googleapis.com/auth/drive",
]
DRIVE = "https://www.googleapis.com/drive/v3/files"
SLIDES = "https://slides.googleapis.com/v1/presentations"


def deck_url(deck_id: str) -> str:
    return f"https://docs.google.com/presentation/d/{deck_id}/edit"


def session() -> AuthorizedSession:
    creds, _ = google.auth.default(scopes=SCOPES)
    return AuthorizedSession(creds)


class DeckExists(RuntimeError):
    """A deck for this report and month exists, and replacing it wasn't asked for."""


def existing_decks(s: AuthorizedSession, report_key: str, month_key: str) -> list[dict[str, Any]]:
    # Only validated values reach this query: report_key from the registry, month_key from a
    # date (CLAUDE.md § SQL applies to Drive queries too).
    query = (
        f"appProperties has {{ key='report_type' and value='{report_key}' }} "
        f"and appProperties has {{ key='report_month' and value='{month_key}' }} "
        "and trashed = false"
    )
    resp = s.get(DRIVE, params={"q": query, "fields": "files(id,name)"}, timeout=30)
    resp.raise_for_status()
    files: list[dict[str, Any]] = resp.json().get("files", [])
    return files


def trash_existing(s: AuthorizedSession, report_key: str, month_key: str) -> None:
    for f in existing_decks(s, report_key, month_key):
        log.info("Trashing previous deck for %s: %s (%s)", month_key, f["name"], f["id"])
        s.patch(f"{DRIVE}/{f['id']}", json={"trashed": True}, timeout=30).raise_for_status()


def copy_template(s, template_id: str, title: str, report_key: str, month: date) -> str:
    body = {
        "name": f"{title} — {month:%B %Y}",
        "appProperties": {"report_type": report_key, "report_month": f"{month:%Y-%m}"},
    }
    resp = s.post(f"{DRIVE}/{template_id}/copy", json=body, timeout=60)
    resp.raise_for_status()
    return resp.json()["id"]


def fill(s: AuthorizedSession, deck_id: str, values: dict[str, str]) -> None:
    requests_: list[Any] = [
        {
            "replaceAllText": {
                "containsText": {"text": "{{" + key + "}}", "matchCase": True},
                "replaceText": value,
            }
        }
        for key, value in values.items()
    ]
    resp = s.post(f"{SLIDES}/{deck_id}:batchUpdate", json={"requests": requests_}, timeout=60)
    resp.raise_for_status()


def leftover_placeholders(s: AuthorizedSession, deck_id: str) -> list[str]:
    resp = s.get(f"{SLIDES}/{deck_id}", timeout=60)
    resp.raise_for_status()
    text = json.dumps(resp.json())
    found, start = [], 0
    while (i := text.find("{{", start)) != -1:
        end = text.find("}}", i)
        found.append(text[i : end + 2])
        start = end + 2
    return found


def create_deck(
    template_id: str,
    report_key: str,
    title: str,
    month: date,
    values: dict[str, str],
    *,
    replace: bool = True,
) -> str:
    """Copy the template and fill it. An existing deck for the month is trashed only if
    `replace`; otherwise `DeckExists` is raised and nothing is touched (D5)."""
    s = session()
    month_key = f"{month:%Y-%m}"
    if replace:
        trash_existing(s, report_key, month_key)
    elif existing_decks(s, report_key, month_key):
        raise DeckExists(
            f"A {title} deck for {month:%B %Y} already exists; ask to regenerate it to replace it"
        )
    deck_id = copy_template(s, template_id, title, report_key, month)
    fill(s, deck_id, values)
    leftovers = leftover_placeholders(s, deck_id)
    if leftovers:
        raise RuntimeError(f"Unfilled placeholders in deck {deck_id}: {leftovers}")
    return deck_id
