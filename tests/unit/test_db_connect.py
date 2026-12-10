"""db.connect: an unreachable database fails fast instead of hanging a Slack reply."""

from typing import Any

import pytest

import db


def test_connect_passes_url_autocommit_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    sentinel = object()

    def fake_connect(*args: Any, **kwargs: Any) -> object:
        calls.append((args, kwargs))
        return sentinel

    monkeypatch.setenv("DATABASE_URL", "postgresql://u@localhost/x")
    monkeypatch.setattr(db.psycopg, "connect", fake_connect)

    assert db.connect() is sentinel
    assert calls == [
        (
            ("postgresql://u@localhost/x",),
            {"autocommit": True, "connect_timeout": db.CONNECT_TIMEOUT},
        )
    ]


def test_connect_timeout_is_short_and_positive() -> None:
    assert 0 < db.CONNECT_TIMEOUT <= 30
