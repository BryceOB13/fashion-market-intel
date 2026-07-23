"""Test-suite configuration for the tests/ directory.

Registers the pg_dialect marker defensively: CI configuration may also
register it in pytest.ini options, and addinivalue_line is additive, so
double registration is harmless while a missing registration would turn
every marked test into a PytestUnknownMarkWarning.
"""

import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "pg_dialect: executes against a live PostgreSQL (DATABASE_URL); "
        "skipped unless the environment provides a postgres DSN",
    )


@pytest.fixture(autouse=True)
def _no_ambient_database_url(request, monkeypatch):
    """Every test runs without DATABASE_URL unless it opted into Postgres.

    connect() treats an ambient DATABASE_URL as an instruction to use the
    production engine, so one ambient variable turns a DuckDB-fixture test
    into a query against a live PostgreSQL. This is a real failure mode, not
    a hypothetical one: a module that loads .env at import time publishes it
    into os.environ for the rest of the pytest process, and results then
    depend on collection order. Removing the variable here, per test, makes
    the suite's result independent of collection order; the pg_dialect lane
    is the one place the DSN is the point, so it keeps the variable.
    """
    if request.node.get_closest_marker("pg_dialect"):
        return
    monkeypatch.delenv("DATABASE_URL", raising=False)
