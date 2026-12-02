"""A database migrated 001 → 002 → 003 must have the same structure as a fresh schema.sql."""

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


def columns(url: str) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(
            """
            SELECT column_name, data_type, is_nullable, column_default
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'report_runs'
            ORDER BY column_name
            """
        ).fetchall()


def indexes(url: str) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(
            """
            SELECT indexname, indexdef FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'report_runs'
            ORDER BY indexname
            """
        ).fetchall()


def constraints(url: str) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(
            """
            SELECT contype, pg_get_constraintdef(oid) FROM pg_constraint
            WHERE conrelid = 'public.report_runs'::regclass
            ORDER BY contype, pg_get_constraintdef(oid)
            """
        ).fetchall()


def test_migration_files_are_the_expected_chain() -> None:
    assert [f.name for f in MIGRATIONS] == [
        "001_init.sql",
        "002_report_type.sql",
        "003_report_type_no_default.sql",
    ]


def test_migrations_match_schema(make_database: Callable[[], str]) -> None:
    fresh, migrated = make_database(), make_database()
    apply(fresh, [ROOT / "schema.sql"])
    apply(migrated, MIGRATIONS)

    # Column order differs (ALTER TABLE appends report_type), so compare by name.
    assert columns(migrated) == columns(fresh)
    assert indexes(migrated) == indexes(fresh)
    assert constraints(migrated) == constraints(fresh)

    names = {c[0] for c in columns(fresh)}
    assert "report_type" in names
    assert {i[0] for i in indexes(fresh)} == {
        "report_runs_pkey",
        "one_running_run_per_type_month",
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
