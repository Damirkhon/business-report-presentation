"""Fixtures for the MCP server tests: era parametrization and the `agent.tools` seams."""

import pytest

from tests.mcp.fakes import ERAS, FakeClaim, FakeDB, FakeJobs, Mode


@pytest.fixture(params=list(ERAS))
def mode(request: pytest.FixtureRequest) -> Mode:
    value: Mode = request.param
    return value


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> FakeDB:
    fake = FakeDB()
    monkeypatch.setattr("agent.tools._query", fake)
    return fake


@pytest.fixture
def claim(monkeypatch: pytest.MonkeyPatch) -> FakeClaim:
    fake = FakeClaim()
    monkeypatch.setattr("agent.tools.pipeline.claim_run", fake)
    return fake


@pytest.fixture
def jobs() -> FakeJobs:
    return FakeJobs()
