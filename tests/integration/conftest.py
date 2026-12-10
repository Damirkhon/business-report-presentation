"""Real Postgres for integration tests: one testcontainers container per session.

Each test gets an empty `report_runs` and `agent_conversations` (truncated, ids restarted)
and `DATABASE_URL` pointing at the container. Tests that need other databases create them in the same
container via `make_database`.
"""

import re
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import psycopg
import pytest
from testcontainers.community.postgres import PostgresContainer

ROOT = Path(__file__).resolve().parents[2]


def plain_url(url: str) -> str:
    """testcontainers returns SQLAlchemy URLs (postgresql+psycopg2://); psycopg 3 wants plain."""
    return re.sub(r"^postgresql\+\w+://", "postgresql://", url)


def with_dbname(url: str, dbname: str) -> str:
    return url.rsplit("/", 1)[0] + "/" + dbname


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    with PostgresContainer("postgres:16") as pg:
        url = plain_url(pg.get_connection_url())
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute((ROOT / "schema.sql").read_text())
        yield url


@pytest.fixture
def database_url(postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        conn.execute("TRUNCATE report_runs, agent_conversations RESTART IDENTITY")
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    yield postgres_url


@pytest.fixture
def conn(database_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(database_url, autocommit=True) as c:
        yield c


@pytest.fixture
def make_database(postgres_url: str) -> Iterator[Callable[[], str]]:
    """Create throwaway databases in the session container; dropped after the test."""
    created: list[str] = []

    def make() -> str:
        name = f"t_{uuid.uuid4().hex[:12]}"
        with psycopg.connect(postgres_url, autocommit=True) as admin:
            admin.execute(f'CREATE DATABASE "{name}"')
        created.append(name)
        return with_dbname(postgres_url, name)

    yield make

    with psycopg.connect(postgres_url, autocommit=True) as admin:
        for name in created:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
