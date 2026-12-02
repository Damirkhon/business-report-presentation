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


def trash_existing(s: AuthorizedSession, report_key: str, month_key: str) -> None:
    query = (
        f"appProperties has {{ key='report_type' and value='{report_key}' }} "
        f"and appProperties has {{ key='report_month' and value='{month_key}' }} "
        "and trashed = false"
    )
    resp = s.get(DRIVE, params={"q": query, "fields": "files(id,name)"}, timeout=30)
    resp.raise_for_status()
    for f in resp.json().get("files", []):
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
    template_id: str, report_key: str, title: str, month: date, values: dict[str, str]
) -> str:
    s = session()
    trash_existing(s, report_key, f"{month:%Y-%m}")
    deck_id = copy_template(s, template_id, title, report_key, month)
    fill(s, deck_id, values)
    leftovers = leftover_placeholders(s, deck_id)
    if leftovers:
        raise RuntimeError(f"Unfilled placeholders in deck {deck_id}: {leftovers}")
    return deck_id
