"""Extract the resale_cultural_source_schema.xlsx workbook into machine-readable spec JSON.

The workbook is the design contract for the Fashion Market Intelligence System.
This script is the only bridge between the workbook and the codebase: every
generated JSON file in spec/ is derived from a named sheet, and the code is
built (and fidelity-checked) against those JSON files, never against the xlsx
directly.

Run:  uv run python scripts/extract_spec.py
"""

from __future__ import annotations

import json
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parent.parent
WORKBOOK = ROOT / "spec" / "resale_cultural_source_schema.xlsx"
OUT = ROOT / "spec"


def rows(ws, min_row: int):
    for row in ws.iter_rows(min_row=min_row, values_only=True):
        if any(v is not None and str(v).strip() for v in row):
            yield [str(v).strip() if v is not None else None for v in row]


def dump(name: str, payload) -> None:
    path = OUT / f"{name}.json"
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    n = len(payload) if isinstance(payload, list) else len(payload.get("rows", payload))
    print(f"{path.name}: {n} records")


def main() -> None:
    wb = openpyxl.load_workbook(WORKBOOK, data_only=True)

    # SOURCES: source/document, type, URL, contribution, reviewed date
    ws = wb["SOURCES"]
    dump(
        "sources",
        [
            {
                "source": r[0],
                "type": r[1],
                "url": r[2],
                "verified_contribution": r[3],
                "reviewed": r[4],
            }
            for r in rows(ws, 6)
        ],
    )

    # Unified Schema: table, field, duckdb type, required, applies_to, definition, rule
    ws = wb["Unified Schema"]
    dump(
        "unified_schema",
        [
            {
                "table": r[0],
                "field": r[1],
                "duckdb_type": r[2],
                "required": r[3],
                "applies_to": r[4],
                "definition": r[5],
                "derivation_rule": r[6],
            }
            for r in rows(ws, 6)
        ],
    )

    # Table Model: table, grain, primary key, contents, partitions, notes
    ws = wb["Table Model"]
    dump(
        "table_model",
        [
            {
                "table": r[0],
                "grain": r[1],
                "primary_key": r[2],
                "core_contents": r[3],
                "parquet_partitions": r[4],
                "implementation_notes": r[5],
            }
            for r in rows(ws, 6)
        ],
    )

    # Controlled Values: domain, value, meaning, used_by
    ws = wb["Controlled Values"]
    dump(
        "controlled_values",
        [
            {"domain": r[0], "value": r[1], "meaning": r[2], "used_by": r[3]}
            for r in rows(ws, 6)
        ],
    )

    # Metrics: metric, definition, grain, interpretation, pit rule
    ws = wb["Metrics"]
    dump(
        "metrics",
        [
            {
                "metric": r[0],
                "definition": r[1],
                "grain": r[2],
                "interpretation": r[3],
                "point_in_time_rule": r[4],
            }
            for r in rows(ws, 6)
        ],
    )

    # Source Mappings: source, canonical field, source field, availability, state, type, notes
    ws = wb["Source Mappings"]
    dump(
        "source_mappings",
        [
            {
                "source": r[0],
                "canonical_field": r[1],
                "source_field": r[2],
                "availability": r[3],
                "state_grain": r[4],
                "duckdb_type": r[5],
                "mapping_notes": r[6],
            }
            for r in rows(ws, 6)
        ],
    )

    # Source Overview: 12 columns
    ws = wb["Source Overview"]
    dump(
        "source_overview",
        [
            {
                "service": r[0],
                "family": r[1],
                "public_grain": r[2],
                "coverage_reviewed": r[3],
                "observed_fields": r[4],
                "ingestion_route": r[5],
                "limitations": r[6],
                "playwright_requirement": r[7],
                "acquisition_mode": r[8],
                "research_value": r[9],
                "active_example": r[10],
                "sold_example": r[11],
            }
            for r in rows(ws, 6)
        ],
    )

    # Field Matrix: canonical field, group, then one column per source
    ws = wb["Field Matrix"]
    header = next(ws.iter_rows(min_row=5, max_row=5, values_only=True))
    source_cols = [str(h) for h in header[2:] if h]
    dump(
        "field_matrix",
        [
            {
                "canonical_field": r[0],
                "group": r[1],
                "availability": dict(zip(source_cols, r[2 : 2 + len(source_cols)])),
            }
            for r in rows(ws, 6)
        ],
    )

    # Architecture: layer, technology, recommendation, why, responsibility, note
    ws = wb["Architecture"]
    dump(
        "architecture",
        [
            {
                "layer": r[0],
                "technology": r[1],
                "recommendation": r[2],
                "why_it_fits": r[3],
                "primary_responsibility": r[4],
                "implementation_note": r[5],
            }
            for r in rows(ws, 6)
        ],
    )

    # Product Model: research question side (cols 0-2) + data product side (cols 4-5 with grain)
    ws = wb["Product Model"]
    questions, products = [], []
    for r in rows(ws, 6):
        if r[0]:
            questions.append(
                {"research_question": r[0], "what_it_asks": r[1], "required_output": r[2]}
            )
        if len(r) > 4 and r[4]:
            products.append(
                {
                    "data_product": r[4],
                    "purpose": r[5],
                    "grain": r[6] if len(r) > 6 else None,
                }
            )
    dump("product_model", {"research_questions": questions, "data_products": products})

    # Data Profile: dataset, grain, primary key, core fields, role, why
    ws = wb["Data Profile"]
    dump(
        "data_profile",
        [
            {
                "dataset": r[0],
                "grain": r[1],
                "primary_key": r[2],
                "core_fields": r[3],
                "analytical_role": r[4],
                "why_it_exists": r[5],
            }
            for r in rows(ws, 6)
        ],
    )

    # LLM + Exa: numbered workflow steps then Exa research modes
    ws = wb["LLM + Exa"]
    steps, modes = [], []
    for r in rows(ws, 6):
        if r[0] and r[0].replace(".", "").isdigit():
            steps.append(
                {
                    "step": int(float(r[0])),
                    "stage": r[1],
                    "behavior": r[2],
                    "persisted_output": r[3],
                    "technology": r[4],
                }
            )
        elif r[0] and r[0] not in ("Exa research mode",) and r[1] and not steps == []:
            modes.append(
                {
                    "research_mode": r[0],
                    "query_pattern": r[1],
                    "filters": r[2],
                    "purpose": r[3],
                }
            )
    dump("llm_exa", {"workflow_steps": steps, "exa_research_modes": modes})

    # Collection Standard: step, control, procedure, acceptance, status
    ws = wb["Collection Standard"]
    dump(
        "collection_standard",
        [
            {
                "step": int(float(r[0])),
                "control": r[1],
                "required_procedure": r[2],
                "acceptance_evidence": r[3],
                "status": r[4],
            }
            for r in rows(ws, 6)
            if r[0] and r[0].replace(".", "").isdigit()
        ],
    )

    # Data Intake: header row is the column contract; example row kept as documentation
    ws = wb["Data Intake"]
    all_rows = list(rows(ws, 5))
    columns = [c for c in all_rows[0] if c]
    example = dict(zip(columns, all_rows[1])) if len(all_rows) > 1 else {}
    dump("intake_template", {"columns": columns, "example_row": example})


if __name__ == "__main__":
    main()
