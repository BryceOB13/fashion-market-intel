"""Deterministic spec-versus-code fidelity checker.

Verifies that the implementation matches the extracted workbook contract
in spec/*.json (Unified Schema, Table Model, Controlled Values, Metrics,
Data Intake, LLM + Exa and Source Overview sheets). Every check compares
runtime objects against the spec loaded through fmi.spec, so a workbook
re-extraction moves the goalposts automatically and nothing is hardcoded
except the workbook's own headline counts (16 tables, 199 fields,
18 metrics, 14 workflow steps).

Checks:

a. DDL: every spec table and field exists in an fmi.db-applied in-memory
   DuckDB database, the canonical tables carry exactly the 199 spec
   columns, and NOT NULL matches the sheet's required column.
b. Enums: every Controlled Values sheet value is present in
   fmi.vocab.controlled_values.DOMAINS.
c. Metrics: fmi.metrics.definitions.REGISTRY keys equal the 18 spec
   metric names exactly and every metric binds an as_of parameter
   (templates moved from $as_of to `? /*as_of*/` qmark markers
   2026-08-05; the discovered MetricDef.params list is the contract).
d. Intake: fmi.capture.imports.intake_csv.INTAKE_COLUMNS equals the spec
   intake column list, in order.
e. Models: fmi.models.MODEL_BY_TABLE covers all 16 tables and each
   model's field names match the spec fields for its table.
f. Agent: fmi.agent.graph.STAGES equals the 14 LLM + Exa stage names,
   in order.
g. Capture surface: a versioned page adapter exists for each rendered
   page source (Grailed, Vestiaire, Poshmark, Depop, GOAT, The RealReal,
   Vogue Runway, Wayback) and an API client or import module exists for
   eBay, StockX, Exa and Reddit.

Each target is imported lazily inside its own check; an ImportError is
reported as a failing check naming the missing module, never a crash,
because other build agents may still be filling those modules in.

Run:  .venv/bin/python scripts/fidelity_check.py
Exit status is 1 on any gap. main() is importable and returns the report
dict; tests/test_fidelity.py asserts on it.
"""

from __future__ import annotations

import importlib
import inspect
import sys
from pathlib import Path
from typing import Callable

# Make the script runnable even when the editable install's .pth file is
# skipped (see the cloud-synced-folder note under 'Install and run the tests'
# in README.md).
_SRC = Path(__file__).resolve().parent.parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

EXPECTED_TABLES = 16
EXPECTED_FIELDS = 199
EXPECTED_METRICS = 18
EXPECTED_STAGES = 14

# Rendered page sources that must have a versioned adapter module.
# Values are candidate module paths, tried in order, because the adapter
# modules are built concurrently and naming may settle late.
ADAPTER_MODULES: dict[str, list[str]] = {
    "Grailed": ["fmi.capture.adapters.grailed"],
    "Vestiaire": [
        "fmi.capture.adapters.vestiaire",
        "fmi.capture.adapters.vestiaire_collective",
    ],
    "Poshmark": ["fmi.capture.adapters.poshmark"],
    "Depop": ["fmi.capture.adapters.depop"],
    "GOAT": ["fmi.capture.adapters.goat"],
    "The RealReal": [
        "fmi.capture.adapters.therealreal",
        "fmi.capture.adapters.the_realreal",
        "fmi.capture.adapters.realreal",
    ],
    "Vogue Runway": [
        "fmi.capture.adapters.vogue_runway",
        "fmi.capture.adapters.vogue",
    ],
    "Wayback": [
        "fmi.capture.adapters.wayback",
        "fmi.capture.adapters.wayback_machine",
        "fmi.capture.adapters.internet_archive",
    ],
}

# Official API clients and authorized-data import modules.
CLIENT_MODULES: dict[str, list[str]] = {
    "eBay": ["fmi.capture.apis.ebay"],
    "StockX": ["fmi.capture.apis.stockx"],
    "Exa": ["fmi.capture.apis.exa"],
    "Reddit": [
        "fmi.capture.imports.reddit_local",
        "fmi.capture.imports.reddit_archive",
        "fmi.capture.apis.reddit",
    ],
}


def check_ddl() -> list[str]:
    """Spec tables, fields and requiredness versus the applied database."""
    from fmi import spec
    from fmi.db import ddl
    from fmi.db.connection import connect

    problems: list[str] = []
    spec_tables = spec.tables()
    if len(spec_tables) != EXPECTED_TABLES:
        problems.append(
            f"spec defines {len(spec_tables)} tables, expected {EXPECTED_TABLES}"
        )
    n_fields = sum(len(rows) for rows in spec_tables.values())
    if n_fields != EXPECTED_FIELDS:
        problems.append(
            f"spec defines {n_fields} fields, expected {EXPECTED_FIELDS}"
        )

    conn = connect(":memory:", apply_schema=True)
    try:
        rows = conn.execute(
            """
            SELECT t.table_name, c.column_name, c.is_nullable
            FROM information_schema.columns AS c
            JOIN information_schema.tables AS t
                ON t.table_catalog = c.table_catalog
               AND t.table_schema = c.table_schema
               AND t.table_name = c.table_name
            WHERE t.table_type = 'BASE TABLE' AND t.table_schema = 'main'
            """
        ).fetchall()
    finally:
        conn.close()

    db_columns: dict[str, dict[str, str]] = {}
    for table, column, nullable in rows:
        db_columns.setdefault(table, {})[column] = nullable

    for table, spec_rows in spec_tables.items():
        if table not in db_columns:
            problems.append(f"table {table} missing from applied database")
            continue
        pk_columns = set(ddl.primary_key_columns(table))
        for row in spec_rows:
            field = row["field"]
            nullable = db_columns[table].get(field)
            if nullable is None:
                problems.append(f"column {table}.{field} missing from database")
                continue
            required = row["required"] == "yes"
            if required and nullable != "NO":
                problems.append(
                    f"column {table}.{field} must be NOT NULL (required=yes)"
                )
            if not required and nullable == "NO" and field not in pk_columns:
                problems.append(
                    f"column {table}.{field} must be nullable "
                    f"(required={row['required']})"
                )
        extra = set(db_columns[table]) - {r["field"] for r in spec_rows}
        if extra:
            problems.append(
                f"table {table} has columns not in the spec: {sorted(extra)}"
            )

    db_total = sum(
        len(cols) for table, cols in db_columns.items() if table in spec_tables
    )
    if db_total != EXPECTED_FIELDS:
        problems.append(
            f"canonical tables carry {db_total} columns, expected {EXPECTED_FIELDS}"
        )
    return problems


def check_enums() -> list[str]:
    """Every Controlled Values sheet value is present in DOMAINS."""
    from fmi import spec
    from fmi.vocab.controlled_values import DOMAINS

    problems: list[str] = []
    for domain, values in spec.controlled_domains().items():
        enum_cls = DOMAINS.get(domain)
        if enum_cls is None:
            problems.append(f"domain {domain!r} missing from DOMAINS")
            continue
        have = {member.value for member in enum_cls}
        for value in values:
            if value not in have:
                problems.append(
                    f"value {value!r} of domain {domain!r} missing from "
                    f"{enum_cls.__name__}"
                )
    return problems


def check_metrics() -> list[str]:
    """REGISTRY keys equal the 18 spec metrics; every metric binds as_of.

    Templates moved from $-named params to `? /*name*/` qmark markers
    (2026-08-05, the dual-engine SQL rewrite), so the point-in-time
    contract is read off the mechanically discovered MetricDef.params
    rather than grepping the SQL text for a spelling that no longer
    exists."""
    from fmi import spec
    from fmi.metrics.definitions import REGISTRY

    problems: list[str] = []
    spec_names = [row["metric"] for row in spec.metrics()]
    if len(spec_names) != EXPECTED_METRICS:
        problems.append(
            f"spec defines {len(spec_names)} metrics, expected {EXPECTED_METRICS}"
        )
    missing = sorted(set(spec_names) - set(REGISTRY))
    extra = sorted(set(REGISTRY) - set(spec_names))
    if missing:
        problems.append(f"REGISTRY missing metrics: {missing}")
    if extra:
        problems.append(f"REGISTRY has non-spec metrics: {extra}")
    for name in spec_names:
        metric_def = REGISTRY.get(name)
        if metric_def is None:
            continue
        if "as_of" not in metric_def.params:
            problems.append(f"metric {name!r} does not bind an as_of parameter")
    return problems


def check_intake() -> list[str]:
    """INTAKE_COLUMNS equals the spec intake column list, in order."""
    from fmi import spec
    from fmi.capture.imports.intake_csv import INTAKE_COLUMNS

    expected = spec.intake_columns()
    if list(INTAKE_COLUMNS) == list(expected):
        return []
    problems = [
        f"INTAKE_COLUMNS has {len(INTAKE_COLUMNS)} columns, "
        f"spec has {len(expected)}"
    ]
    missing = [c for c in expected if c not in INTAKE_COLUMNS]
    extra = [c for c in INTAKE_COLUMNS if c not in expected]
    if missing:
        problems.append(f"missing columns: {missing}")
    if extra:
        problems.append(f"extra columns: {extra}")
    if not missing and not extra:
        problems.append("same columns but different order")
    return problems


def check_models() -> list[str]:
    """MODEL_BY_TABLE covers all 16 tables with spec-matching field names."""
    from fmi import spec
    from fmi.models import MODEL_BY_TABLE

    problems: list[str] = []
    spec_tables = spec.tables()
    for table in spec_tables:
        if table not in MODEL_BY_TABLE:
            problems.append(f"MODEL_BY_TABLE missing table {table}")
    for table in MODEL_BY_TABLE:
        if table not in spec_tables:
            problems.append(f"MODEL_BY_TABLE has non-spec table {table}")
    for table, model in MODEL_BY_TABLE.items():
        spec_rows = spec_tables.get(table)
        if spec_rows is None:
            continue
        expected = {row["field"] for row in spec_rows}
        actual = set(model.model_fields)
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        if missing:
            problems.append(f"model for {table} missing fields: {missing}")
        if extra:
            problems.append(f"model for {table} has non-spec fields: {extra}")
    return problems


def check_agent_stages() -> list[str]:
    """STAGES equals the 14 LLM + Exa workflow stage names, in order."""
    from fmi import spec
    from fmi.agent.graph import STAGES

    expected = [step["stage"] for step in spec.llm_workflow_steps()]
    problems: list[str] = []
    if len(expected) != EXPECTED_STAGES:
        problems.append(
            f"spec defines {len(expected)} workflow steps, "
            f"expected {EXPECTED_STAGES}"
        )
    if list(STAGES) != expected:
        problems.append(f"STAGES {list(STAGES)!r} != spec stages {expected!r}")
    return problems


def _import_first(candidates: list[str]):
    """Import the first available candidate module, or raise ImportError."""
    errors: list[str] = []
    for name in candidates:
        try:
            return importlib.import_module(name)
        except ImportError as exc:
            errors.append(f"{name} ({exc})")
    raise ImportError("no candidate module importable: " + "; ".join(errors))


def _has_versioned_adapter(module) -> bool:
    """True when the module defines a class with a truthy ADAPTER_VERSION."""
    for _, obj in inspect.getmembers(module, inspect.isclass):
        if obj.__module__ != module.__name__:
            continue
        if getattr(obj, "ADAPTER_VERSION", ""):
            return True
    return False


def check_adapters() -> list[str]:
    """A versioned page adapter module exists for each rendered page source."""
    problems: list[str] = []
    for source, candidates in ADAPTER_MODULES.items():
        try:
            module = _import_first(candidates)
        except ImportError as exc:
            problems.append(f"adapter for {source} missing: {exc}")
            continue
        if not _has_versioned_adapter(module):
            problems.append(
                f"adapter module {module.__name__} for {source} defines no "
                "class with a non-empty ADAPTER_VERSION"
            )
    return problems


def check_clients() -> list[str]:
    """API client or import modules exist for eBay, StockX, Exa and Reddit."""
    problems: list[str] = []
    for service, candidates in CLIENT_MODULES.items():
        try:
            _import_first(candidates)
        except ImportError as exc:
            problems.append(f"client module for {service} missing: {exc}")
    return problems


CHECKS: list[tuple[str, Callable[[], list[str]]]] = [
    ("ddl", check_ddl),
    ("enums", check_enums),
    ("metrics", check_metrics),
    ("intake", check_intake),
    ("models", check_models),
    ("agent_stages", check_agent_stages),
    ("adapters", check_adapters),
    ("clients", check_clients),
]


def main() -> dict:
    """Run every check and return the report dict.

    Report shape: {"ok": bool, "failures": int, "checks": [
        {"name": str, "ok": bool, "details": [str, ...]}, ...]}.
    A check that raises is reported as failing with the exception text
    (ImportError names the module), never propagated.
    """
    checks: list[dict] = []
    for name, func in CHECKS:
        try:
            details = func()
        except ImportError as exc:
            details = [f"import failed: {exc}"]
        except Exception as exc:  # noqa: BLE001 - report, never crash
            details = [f"check raised {type(exc).__name__}: {exc}"]
        checks.append({"name": name, "ok": not details, "details": details})
    failures = sum(1 for c in checks if not c["ok"])
    return {"ok": failures == 0, "failures": failures, "checks": checks}


def _print_report(report: dict) -> None:
    for check in report["checks"]:
        mark = "PASS" if check["ok"] else "FAIL"
        print(f"[{mark}] {check['name']}")
        for detail in check["details"]:
            print(f"       - {detail}")
    total = len(report["checks"])
    print(f"{total - report['failures']}/{total} checks passed")


if __name__ == "__main__":
    result = main()
    _print_report(result)
    sys.exit(0 if result["ok"] else 1)
