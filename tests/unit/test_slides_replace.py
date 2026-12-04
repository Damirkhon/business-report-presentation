"""slides.create_deck with `replace` (Slack spec AC-1.1), against a fake Drive/Slides session.

`slides.session()` is monkeypatched, so no Google credentials or network are involved. The
fake records every get/patch/post and answers by URL.
"""

from datetime import date
from typing import Any

import pytest

import slides
from slides import DRIVE, SLIDES, DeckExists, create_deck

OCT = date(2026, 10, 1)
TITLE = "Monthly Business Review"
VALUES = {"headline": "Revenue up"}
NEW_ID = "new-deck"


class FakeResponse:
    def __init__(self, body: dict[str, Any] | None = None) -> None:
        self.body = body or {}

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict[str, Any]:
        return self.body


class FakeSession:
    """Answers the Drive list query with `existing`; the deck itself has no placeholders."""

    def __init__(self, existing: list[dict[str, Any]]) -> None:
        self.existing = existing
        self.gets: list[tuple[str, dict[str, Any]]] = []
        self.patches: list[tuple[str, dict[str, Any]]] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, params: dict[str, Any] | None = None, **_: Any) -> FakeResponse:
        self.gets.append((url, params or {}))
        if url == DRIVE:
            return FakeResponse({"files": self.existing})
        if url == f"{SLIDES}/{NEW_ID}":
            return FakeResponse({"slides": [{"text": "Revenue up"}]})
        raise AssertionError(f"unexpected GET {url}")

    def patch(self, url: str, json: dict[str, Any], **_: Any) -> FakeResponse:
        self.patches.append((url, json))
        return FakeResponse()

    def post(self, url: str, json: dict[str, Any], **_: Any) -> FakeResponse:
        self.posts.append((url, json))
        if url.endswith("/copy"):
            return FakeResponse({"id": NEW_ID})
        return FakeResponse()

    @property
    def copies(self) -> list[tuple[str, dict[str, Any]]]:
        return [p for p in self.posts if p[0].endswith("/copy")]

    @property
    def fills(self) -> list[tuple[str, dict[str, Any]]]:
        return [p for p in self.posts if p[0].endswith(":batchUpdate")]


OLD = [{"id": "old-deck", "name": f"{TITLE} — October 2026"}]


def install(monkeypatch: pytest.MonkeyPatch, existing: list[dict[str, Any]]) -> FakeSession:
    fake = FakeSession(existing)
    monkeypatch.setattr(slides, "session", lambda: fake)
    return fake


def test_no_replace_with_existing_deck_raises_and_touches_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = install(monkeypatch, OLD)

    with pytest.raises(DeckExists) as info:
        create_deck("tmpl", "mbr", TITLE, OCT, VALUES, replace=False)

    message = str(info.value)
    assert TITLE in message
    assert "October 2026" in message
    assert "regenerate" in message
    assert s.patches == []  # nothing trashed
    assert s.posts == []  # no copy, no fill
    assert [url for url, _ in s.gets] == [DRIVE]


def test_deck_exists_is_a_runtime_error() -> None:
    assert issubclass(DeckExists, RuntimeError)


def test_no_replace_without_existing_deck_copies_and_fills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = install(monkeypatch, [])

    assert create_deck("tmpl", "mbr", TITLE, OCT, VALUES, replace=False) == NEW_ID

    assert s.patches == []
    assert [url for url, _ in s.copies] == [f"{DRIVE}/tmpl/copy"]
    assert s.copies[0][1]["appProperties"] == {"report_type": "mbr", "report_month": "2026-10"}
    assert [url for url, _ in s.fills] == [f"{SLIDES}/{NEW_ID}:batchUpdate"]


@pytest.mark.parametrize("kwargs", [{"replace": True}, {}])
def test_replace_trashes_existing_then_copies(
    monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, bool]
) -> None:
    """Previous behaviour, also the default."""
    s = install(monkeypatch, OLD)

    assert create_deck("tmpl", "mbr", TITLE, OCT, VALUES, **kwargs) == NEW_ID

    assert s.patches == [(f"{DRIVE}/old-deck", {"trashed": True})]
    assert len(s.copies) == 1
    assert len(s.fills) == 1


@pytest.mark.parametrize("replace", [True, False])
def test_drive_query_contains_only_registry_key_and_month(
    monkeypatch: pytest.MonkeyPatch, replace: bool
) -> None:
    s = install(monkeypatch, [])

    create_deck("tmpl", "mbr", f"{TITLE} 'quoted'", date(2026, 1, 1), VALUES, replace=replace)

    drive_queries = [params["q"] for url, params in s.gets if url == DRIVE]
    expected = (
        "appProperties has { key='report_type' and value='mbr' } "
        "and appProperties has { key='report_month' and value='2026-01' } "
        "and trashed = false"
    )
    assert drive_queries == [expected]
    assert "quoted" not in drive_queries[0]  # the title never reaches the query
