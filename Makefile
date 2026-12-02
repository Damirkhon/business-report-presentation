.PHONY: format check test test-unit cov

format:
	uv run ruff format .
	uv run ruff check --fix .

check:
	uv run ruff format --check .
	uv run ruff check .
	uv run mypy --ignore-missing-imports *.py reports/ $(wildcard agent/) tests/

# Everything, including tests that start a Postgres container (needs Docker).
test:
	uv run pytest -q

# Fast subset: no Docker, no network.
test-unit:
	uv run pytest -q -m "not docker"

cov:
	uv run pytest -q --cov=. --cov-report=term-missing
