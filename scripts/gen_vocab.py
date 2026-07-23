"""Generate src/fmi/vocab/controlled_values.py from the extracted spec.

Two sources of vocabulary:

1. The Controlled Values sheet (spec/controlled_values.json): the workbook's
   explicit, versioned enum lists.
2. Enum lists embedded in Unified Schema field definitions (for example
   capture_runs.result_status: "success, partial, blocked, ..."). These are
   curated below as SCHEMA_INLINE_ENUMS; the generator verifies every curated
   value literally appears in the cited field's definition text, so drift
   between the workbook and the code fails loudly at generation time.

Run:  uv run python scripts/gen_vocab.py
"""

from __future__ import annotations

import json
import keyword
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "spec"
OUT = ROOT / "src" / "fmi" / "vocab" / "controlled_values.py"

# (enum class name, unified-schema "table.field" citation, values)
SCHEMA_INLINE_ENUMS: list[tuple[str, str, list[str]]] = [
    (
        "AccessBasis",
        "capture_runs.access_basis",
        ["official_api", "account_export", "public_page_permitted", "archive", "local_owned"],
    ),
    (
        "ResultStatus",
        "capture_runs.result_status",
        ["success", "partial", "blocked", "validation_failed", "skipped"],
    ),
    (
        "SourceRecordType",
        "raw_observations.source_record_type",
        [
            "listing",
            "product",
            "variant_market",
            "sale",
            "order",
            "collection_review",
            "article",
            "post",
            "comment",
            "archive_snapshot",
        ],
    ),
    (
        "SizeSystem",
        "resale_listings.size_system",
        ["US", "UK", "EU", "JP", "alpha", "waist", "footwear", "one_size", "unknown"],
    ),
    (
        "ConditionNorm",
        "resale_listings.condition_norm",
        ["new", "new_with_tags", "like_new", "excellent", "good", "fair", "poor", "unknown"],
    ),
    (
        "ListingStatus",
        "listing_snapshots.status",
        ["active", "sold", "reserved", "deleted", "expired", "unavailable", "unknown"],
    ),
    (
        "ListedAtPrecision",
        "listing_snapshots.listed_at_precision",
        ["exact", "date", "month", "interval", "relative", "unknown"],
    ),
    (
        "SoldAtPrecision",
        "sale_events.sold_at_precision",
        ["exact", "date", "interval"],
    ),
    (
        "SeasonType",
        "collections.season_type",
        [
            "spring_summer",
            "fall_winter",
            "resort",
            "pre_fall",
            "couture",
            "menswear",
            "capsule",
            "other",
        ],
    ),
    (
        "DocumentType",
        "cultural_documents.document_type",
        [
            "contemporaneous_review",
            "retrospective",
            "campaign_copy",
            "product_copy",
            "interview",
            "news",
            "forum_post",
            "comment",
            "archive_snapshot",
        ],
    ),
    (
        "EntityType",
        "fashion_entities.entity_type",
        [
            "brand",
            "designer",
            "collection",
            "garment",
            "silhouette",
            "material",
            "technique",
            "treatment",
            "inspiration",
            "era",
            "subculture",
            "referenced_person",
            "place",
            "color",
            "controversy",
            "campaign_term",
        ],
    ),
    (
        "Stance",
        "evidence_spans.stance",
        ["positive", "negative", "mixed", "neutral", "controversial", "descriptive"],
    ),
    (
        "Predicate",
        "fashion_relationships.predicate",
        [
            "inspired_by",
            "references",
            "designed_by",
            "part_of_collection",
            "uses_material",
            "uses_technique",
            "has_silhouette",
            "compared_to",
            "praised_for",
            "criticized_for",
            "controversial_for",
            "resurges_as",
            "influences",
        ],
    ),
    (
        "SourceObjectType",
        "entity_links.source_object_type",
        ["listing", "product", "sale_event", "document", "post", "comment"],
    ),
    (
        "LinkMethod",
        "entity_links.link_method",
        ["exact_id", "alias", "rule", "embedding", "llm", "human"],
    ),
    (
        "Modality",
        "embeddings.modality",
        ["text", "image", "multimodal"],
    ),
    (
        "SignalGrain",
        "signals_daily.grain",
        ["entity", "collection", "item", "silhouette", "term", "relationship"],
    ),
    (
        "EvalTask",
        "evaluation_results.task",
        [
            "extraction",
            "entity_link",
            "collection_link",
            "sql_generation",
            "retrieval",
            "citation",
            "answer",
        ],
    ),
]

# Controlled Values sheet domain -> enum class name
SHEET_DOMAIN_CLASSES = {
    "availability_code": "AvailabilityCode",
    "capture_method": "CaptureMethod",
    "status": "SheetListingStatus",  # merged with ListingStatus below
    "timestamp_precision": "TimestampPrecision",
    "temporal_role": "TemporalRole",
    "term_type": "TermType",
    "seller_type": "SellerType",
}

SPECIAL_MEMBER_NAMES = {"—": "NOT_OBSERVED", "P/E": "PUBLIC_PLUS_EXPORT", "O/E": "API_PLUS_ACCOUNT"}


def member_name(value: str) -> str:
    if value in SPECIAL_MEMBER_NAMES:
        return SPECIAL_MEMBER_NAMES[value]
    name = re.sub(r"[^0-9a-zA-Z]+", "_", value).strip("_").upper()
    if not name or name[0].isdigit() or keyword.iskeyword(name.lower()):
        name = f"V_{name}"
    return name


def main() -> None:
    schema = json.loads((SPEC / "unified_schema.json").read_text())
    definitions = {f"{r['table']}.{r['field']}": r["definition"] or "" for r in schema}
    sheet_values = json.loads((SPEC / "controlled_values.json").read_text())

    # verify curated inline enums against the workbook text
    for cls, citation, values in SCHEMA_INLINE_ENUMS:
        definition = definitions.get(citation)
        if definition is None:
            raise SystemExit(f"{cls}: no schema row {citation}")
        for v in values:
            if v not in definition:
                raise SystemExit(f"{cls}: value {v!r} not found in definition of {citation}")

    lines: list[str] = [
        '"""Controlled vocabularies for the Fashion Market Intelligence System.',
        "",
        "GENERATED by scripts/gen_vocab.py from spec/controlled_values.json and",
        "spec/unified_schema.json (Controlled Values and Unified Schema sheets).",
        "Do not edit by hand; regenerate after any workbook change.",
        "",
        "The Controlled Values sheet instructs: version these lists with the",
        "pipeline, extend them when evidence demands it, and do not weight the",
        "ontology toward a preselected designer, era or aesthetic.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from enum import Enum",
        "",
        "",
        "class StrEnum(str, Enum):",
        '    """String-valued enum whose str() is the raw controlled value."""',
        "",
        "    def __str__(self) -> str:  # pragma: no cover",
        "        return self.value",
        "",
    ]

    def emit(cls: str, doc: str, pairs: list[tuple[str, str, str | None]]) -> None:
        lines.append("")
        lines.append(f"class {cls}(StrEnum):")
        lines.append(f'    """{doc}"""')
        lines.append("")
        for value, name, meaning in pairs:
            lines.append(f"    {name} = {value!r}")
            if meaning:
                lines.append(f'    """{meaning}"""')
        lines.append("")

    # sheet-backed enums (skip the status domain duplicated by ListingStatus)
    by_domain: dict[str, list[dict]] = {}
    for row in sheet_values:
        by_domain.setdefault(row["domain"], []).append(row)
    for domain, cls in SHEET_DOMAIN_CLASSES.items():
        if cls == "SheetListingStatus":
            continue
        rows = by_domain.get(domain, [])
        if not rows:
            raise SystemExit(f"missing Controlled Values domain: {domain}")
        emit(
            cls,
            f"Controlled Values sheet, domain '{domain}'.",
            [(r["value"], member_name(r["value"]), r["meaning"]) for r in rows],
        )

    # schema-inline enums
    for cls, citation, values in SCHEMA_INLINE_ENUMS:
        emit(
            cls,
            f"Unified Schema sheet, {citation}.",
            [(v, member_name(v), None) for v in values],
        )

    # cross-check: ListingStatus must equal the sheet's status domain
    sheet_status = [r["value"] for r in by_domain.get("status", [])]
    inline_status = next(v for c, _, v in SCHEMA_INLINE_ENUMS if c == "ListingStatus")
    if sorted(sheet_status) != sorted(inline_status):
        raise SystemExit(
            f"status mismatch between sheets: {sheet_status} vs {inline_status}"
        )

    lines.append("")
    lines.append("DOMAINS: dict[str, type[StrEnum]] = {")
    lines.append('    "availability_code": AvailabilityCode,')
    lines.append('    "capture_method": CaptureMethod,')
    lines.append('    "status": ListingStatus,')
    lines.append('    "timestamp_precision": TimestampPrecision,')
    lines.append('    "temporal_role": TemporalRole,')
    lines.append('    "term_type": TermType,')
    lines.append('    "seller_type": SellerType,')
    lines.append("}")
    lines.append("")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines))
    print(f"wrote {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
