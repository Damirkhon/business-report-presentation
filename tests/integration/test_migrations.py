"""A database migrated 001 → … → 004 must have the same structure as a fresh schema.sql (AC-1.1):
every public table, with its columns, indexes and constraints."""

from collections.abc import Callable
from pathlib import Path

import psycopg
import pytest

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = sorted((ROOT / "migrations").glob("*.sql"))


def apply(url: str, files: list[Path]) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        for f in files:
            conn.execute(f.read_text())


def tables(url: str) -> list[str]:
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            """
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        ).fetchall()
    return [r[0] for r in rows]


def columns(url: str) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(
            """
            SELECT table_name, column_name, data_type, is_nullable, column_default
            FROM information_schema.columns
            WHERE table_schema = 'public'
            ORDER BY table_name, column_name
            """
        ).fetchall()


def indexes(url: str) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(
            """
            SELECT tablename, indexname, indexdef FROM pg_indexes
            WHERE schemaname = 'public'
            ORDER BY tablename, indexname
            """
        ).fetchall()


def constraints(url: str) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(
            """
            SELECT c.conrelid::regclass::text, c.contype, pg_get_constraintdef(c.oid)
            FROM pg_constraint c
            JOIN pg_namespace n ON n.oid = c.connamespace
            WHERE n.nspname = 'public'
            ORDER BY 1, 2, 3
            """
        ).fetchall()


def test_migration_files_are_the_expected_chain() -> None:
    assert [f.name for f in MIGRATIONS] == [
        "001_init.sql",
        "002_report_type.sql",
        "003_report_type_no_default.sql",
        "004_agent_conversations.sql",
    ]


def test_migrations_match_schema(make_database: Callable[[], str]) -> None:
    fresh, migrated = make_database(), make_database()
    apply(fresh, [ROOT / "schema.sql"])
    apply(migrated, MIGRATIONS)

    assert tables(migrated) == tables(fresh) == ["agent_conversations", "report_runs"]
    # Column order differs (ALTER TABLE appends columns), so compare by name.
    assert columns(migrated) == columns(fresh)
    assert indexes(migrated) == indexes(fresh)
    assert constraints(migrated) == constraints(fresh)

    cols = {(c[0], c[1]): c[2:] for c in columns(fresh)}
    assert ("report_runs", "report_type") in cols
    assert cols[("report_runs", "origin")] == ("jsonb", "YES", None)
    assert cols[("agent_conversations", "key")][:2] == ("text", "NO")
    assert cols[("agent_conversations", "transport")][:2] == ("text", "NO")
    assert cols[("agent_conversations", "messages")][:2] == ("jsonb", "NO")
    assert cols[("agent_conversations", "updated_at")] == (
        "timestamp with time zone",
        "NO",
        "now()",
    )
    assert {(i[0], i[1]) for i in indexes(fresh)} == {
        ("report_runs", "report_runs_pkey"),
        ("report_runs", "one_running_run_per_type_month"),
        ("agent_conversations", "agent_conversations_pkey"),
        ("agent_conversations", "agent_conversations_updated_at"),
    }


def test_report_type_has_no_default_after_migrations(make_database: Callable[[], str]) -> None:
    url = make_database()
    apply(url, MIGRATIONS)
    with (
        psycopg.connect(url, autocommit=True) as conn,
        pytest.raises(psycopg.errors.NotNullViolation),
    ):
        conn.execute("INSERT INTO report_runs (month, status) VALUES ('2026-10-01', 'running')")


def test_002_backfills_existing_rows_as_mbr(make_database: Callable[[], str]) -> None:
    url = make_database()
    apply(url, MIGRATIONS[:1])
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("INSERT INTO report_runs (month, status) VALUES ('2026-09-01', 'succeeded')")
    apply(url, MIGRATIONS[1:])
    with psycopg.connect(url) as conn:
        assert conn.execute("SELECT report_type FROM report_runs").fetchall() == [("mbr",)]
