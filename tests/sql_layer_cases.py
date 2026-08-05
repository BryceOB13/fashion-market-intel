"""Shared fixture and case registry for the dual-engine SQL layer tests.

Why this module exists: the analytics/metrics/dedup SQL templates were
rewritten from DuckDB-only forms (QUALIFY, $-named parameters, DuckDB
function names) into forms that execute on both DuckDB and PostgreSQL.
The proof obligation is behavioral, not syntactic: every rewritten query
must return the same rows on the same data. So this module owns exactly
three things -- one deterministic dataset, one canonical value form, and
the registry of (template, binds) cases -- and deliberately owns no
execution path. The golden files under tests/golden_sql/ were captured by
running the PRE-rewrite templates over seed() (scripted capture,
2026-08-05); the tests re-run the post-rewrite templates over the same
seed and assert equality against those files, which is what makes the
rewrite provably result-preserving on DuckDB.

Timestamps in the dataset sit at 12:00 UTC on purpose: several templates
convert TIMESTAMPTZ to DATE, which both engines do in the session time
zone, and midday UTC yields the same calendar date in any session zone
between UTC-11 and UTC+11, so goldens do not depend on the machine that
captured them.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable
from uuid import UUID

# --- shared clock ----------------------------------------------------------

AS_OF = "2026-03-31T12:00:00+00:00"
WINDOW_START = "2026-02-01T12:00:00+00:00"


def _ts(y: int, m: int, d: int, hh: int = 12) -> datetime:
    return datetime(y, m, d, hh, tzinfo=timezone.utc)


# --- stable identifiers ----------------------------------------------------
# Fixed UUIDs, not uuid4(): goldens embed these values, so regeneration of
# the dataset must never change an id.

E1 = "00000000-0000-4000-8000-0000000000e1"  # brand acme-archive (resurgent)
E2 = "00000000-0000-4000-8000-0000000000e2"  # brand nova (mainstream)
E3 = "00000000-0000-4000-8000-0000000000e3"  # term entity
E4 = "00000000-0000-4000-8000-0000000000c1"  # collection FW99 (archive era)
E5 = "00000000-0000-4000-8000-0000000000c2"  # collection SS24 (contemporary)

DOC = {i: f"00000000-0000-4000-8000-00000000d{i:03d}" for i in range(1, 10)}
OBS = {i: f"00000000-0000-4000-8000-00000000ab{i:02d}" for i in range(1, 10)}
EVID = {i: f"00000000-0000-4000-8000-00000000ee{i:02d}" for i in range(1, 5)}
REL = {i: f"00000000-0000-4000-8000-00000000aa{i:02d}" for i in range(1, 6)}
SALE = {i: f"00000000-0000-4000-8000-00000000cc{i:02d}" for i in range(1, 20)}
CAP1 = "00000000-0000-4000-8000-00000000f001"
CAP2 = "00000000-0000-4000-8000-00000000f002"  # never inserted: orphan capture
LINK = {i: f"00000000-0000-4000-8000-00000000b{i:03d}" for i in range(1, 40)}


def seed(conn: Any) -> None:
    """Populate one deterministic dataset covering every template's branches.

    The dataset is written through qmark placeholders so the same function
    seeds DuckDB directly and PostgreSQL through the connection adapter.
    It is small enough to read but deliberately exercises: latest-snapshot
    selection with multiple snapshots per listing, window boundaries on
    both sides, sold-status snapshots without sale events (which must add
    nothing), listing/product/variant sale grains, currency and region
    exclusions, GROUPING SETS cohorts, evidence-gated links (one admitted,
    one dated after the cutoff), relisting chains, repost JSON at both flat
    and nested paths, duplicate content hashes, and a features_json value
    that is not a number (the TRY_CAST-equivalence case).
    """

    def ins(table: str, cols: list[str], rows: list[tuple]) -> None:
        placeholders = ", ".join("?" for _ in cols)
        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders})"
        for row in rows:
            conn.execute(sql, list(row))

    ins(
        "fashion_entities",
        ["entity_id", "entity_type", "canonical_name"],
        [
            (E1, "brand", "acme-archive"),
            (E2, "brand", "nova"),
            (E3, "term", "gorpcore"),
            (E4, "collection", "acme FW99"),
            (E5, "collection", "nova SS24"),
        ],
    )

    # listings: identity attributes drive cohorts and near-dup candidates.
    listing_cols = [
        "source", "listing_id", "item_name", "canonical_url", "seller_id",
        "brand", "brand_raw", "category", "subcategory", "size_normalized",
        "size_label", "condition_norm", "region", "product_id", "sku_style_code",
    ]

    def listing(lid, name, seller, brand, cond, region="us", sku=None,
                category="outerwear", sub="jackets", size="m"):
        return ("grailed", lid, name, f"https://grailed.com/listings/{lid}",
                seller, brand, brand, category, sub, size, size.upper(), cond,
                region, None, sku)

    ins("resale_listings", listing_cols, [
        listing("l1", "acme moto jacket", "s9", "acme-archive", "used"),
        listing("l2", "nova parka", "s2", "nova", "good"),
        listing("l3", "nova coat", "s2", "nova", "good"),
        listing("l4", "nova bomber", "s3", "nova", "used"),
        listing("l5", "acme vest eu", "s4", "acme-archive", "used", region="eu"),
        listing("l6", "nova eur windbreaker", "s5", "nova", "good"),
        listing("l7", "acme grail jacket", "s1", "acme-archive", "used", sku="AC-99"),
        listing("l8", "acme grail jacket", "s1", "acme-archive", "used", sku="AC-99"),
        listing("l9", "nova anorak", "s6", "nova", "good"),
        listing("l10", "nova fleece", "s7", "nova", "good"),
        listing("l11", "nova tee 1", "s8", "nova", "good", category="tops", sub="tees", size="l"),
        listing("l12", "nova tee 2", "s8", "nova", "good", category="tops", sub="tees", size="l"),
        listing("l13", "nova tee 3", "s8", "nova", "good", category="tops", sub="tees", size="l"),
        listing("l14", "nova tee 4", "s8", "nova", "good", category="tops", sub="tees", size="l"),
        listing("l15", "nova tee 5", "s8", "nova", "good", category="tops", sub="tees", size="l"),
        listing("l16", "nova tee 6", "s8", "nova", "good", category="tops", sub="tees", size="l"),
    ])

    snap_cols = ["source", "listing_id", "observed_at", "status", "asking_price",
                 "currency", "listed_at", "listed_at_precision"]

    def snap(lid, observed, status, price=None, currency="USD",
             listed=None, precision=None):
        return ("grailed", lid, observed, status,
                None if price is None else Decimal(price), currency,
                listed, precision)

    ins("listing_snapshots", snap_cols, [
        # l1: three in-window snapshots; only the Mar 25 ask may count.
        snap("l1", _ts(2026, 3, 5), "active", "100.00", listed=_ts(2026, 1, 15), precision="date"),
        snap("l1", _ts(2026, 3, 15), "active", "90.00", listed=_ts(2026, 1, 15), precision="date"),
        snap("l1", _ts(2026, 3, 25), "active", "80.00", listed=_ts(2026, 1, 15), precision="date"),
        # l2: latest says sold, but there is NO sale event: supply drops,
        # sold volume must not rise.
        snap("l2", _ts(2026, 3, 10), "active", "200.00", listed=_ts(2026, 2, 20), precision="exact"),
        snap("l2", _ts(2026, 3, 20), "sold", "200.00", listed=_ts(2026, 2, 20), precision="exact"),
        # l3: active before the window opens (opening inventory), ended inside it.
        snap("l3", _ts(2026, 2, 20), "active", "150.00", listed=_ts(2026, 2, 1), precision="date"),
        snap("l3", _ts(2026, 3, 18), "ended", "150.00", listed=_ts(2026, 2, 1), precision="date"),
        # l4: first observed inside the window (a new listing).
        snap("l4", _ts(2026, 3, 12), "active", "120.00", listed=_ts(2026, 3, 12), precision="exact"),
        snap("l4", _ts(2026, 3, 28), "active", "110.00", listed=_ts(2026, 3, 12), precision="exact"),
        # l5: eu region, unknown listed precision (excluded from inventory age).
        snap("l5", _ts(2026, 3, 10), "active", "60.00", listed=_ts(2026, 3, 1), precision="unknown"),
        # l6: EUR ask (excluded wherever base_currency = USD).
        snap("l6", _ts(2026, 3, 14), "active", "70.00", currency="EUR"),
        # l7 -> l8: relisting chain, same seller and sku; l7 disappears,
        # l8 appears. l7 must end without a sale.
        snap("l7", _ts(2026, 2, 1), "active", "75.00"),
        snap("l7", _ts(2026, 2, 10), "active", "72.00"),
        snap("l8", _ts(2026, 3, 2), "active", "70.00"),
        snap("l8", _ts(2026, 3, 26), "active", "68.00"),
        # l9: active then sold, WITH a supporting sale event.
        snap("l9", _ts(2026, 3, 3), "active", "130.00"),
        snap("l9", _ts(2026, 3, 22), "sold", "130.00"),
    ])

    sale_cols = ["sale_event_id", "source", "listing_id", "product_id", "variant_id",
                 "sold_at", "sold_at_precision", "sold_price", "currency",
                 "quantity", "evidence_observation_id"]

    def sale(i, sold_at, price, lid=None, pid=None, vid=None, currency="USD", qty=1):
        return (SALE[i], "grailed", lid, pid, vid, sold_at, "exact",
                Decimal(price), currency, qty, OBS[1])

    ins("sale_events", sale_cols, [
        sale(1, _ts(2026, 3, 21), "125.00", lid="l9"),
        sale(2, _ts(2026, 3, 18), "95.00", lid="l10", qty=2),
        sale(3, _ts(2026, 3, 10), "300.00", pid="p1"),
        sale(4, _ts(2026, 3, 12), "80.00", lid="l5", currency="EUR"),
        sale(5, _ts(2026, 3, 9), "150.00", vid="v1"),
        # nova tee cohort: three sales in the current window ...
        sale(6, _ts(2026, 3, 8), "100.00", lid="l11"),
        sale(7, _ts(2026, 3, 15), "110.00", lid="l12"),
        sale(8, _ts(2026, 3, 22), "121.00", lid="l13"),
        # ... three in the prior window ...
        sale(9, _ts(2026, 2, 5), "90.00", lid="l14"),
        sale(10, _ts(2026, 2, 12), "95.00", lid="l15"),
        sale(11, _ts(2026, 2, 20), "99.00", lid="l16"),
        # ... and two in the window before that (volume acceleration w2).
        sale(12, _ts(2026, 1, 15), "85.00", lid="l14"),
        sale(13, _ts(2026, 1, 20), "88.00", lid="l15", qty=2),
        # acme dormancy-window sale: exactly one event in
        # (as_of - 90d, as_of - 30d], at or under dormancy_max_events = 2.
        sale(14, _ts(2026, 1, 25), "77.00", lid="l7"),
    ])

    link_cols = ["link_id", "source_object_type", "source_object_id", "entity_id",
                 "link_method", "confidence", "evidence_id"]
    listing_entity = {
        "l1": E1, "l2": E2, "l3": E2, "l4": E2, "l5": E1, "l6": E2,
        "l7": E1, "l8": E1, "l9": E2, "l10": E2, "l11": E2, "l12": E2,
        "l13": E2, "l14": E2, "l15": E2, "l16": E2,
    }
    links = [
        (LINK[i + 1], "listing", f"grailed:{lid}", ent, "exact_id", 0.99, None)
        for i, (lid, ent) in enumerate(sorted(listing_entity.items()))
    ]
    links += [
        (LINK[20], "product", "grailed:p1", E2, "exact_id", 0.98, None),
        (LINK[21], "variant", "grailed:v1", E1, "exact_id", 0.97, None),
        # document links (source_object_id carries the document UUID string)
        (LINK[22], "document", DOC[1], E1, "text_evidence", 0.9, None),
        (LINK[23], "document", DOC[3], E1, "text_evidence", 0.9, None),
        (LINK[24], "document", DOC[4], E1, "text_evidence", 0.85, None),
        (LINK[25], "document", DOC[5], E1, "text_evidence", 0.85, None),
        (LINK[26], "document", DOC[6], E2, "text_evidence", 0.8, None),
        (LINK[27], "document", DOC[7], E2, "text_evidence", 0.8, None),
        # collection links: one exact (always admitted), one evidence-gated
        # and admitted (document Mar 5), one evidence-gated and NOT
        # admitted at as_of (observation dated Apr 10), one contemporary.
        (LINK[28], "listing", "grailed:l1", E4, "exact_id", 0.95, None),
        (LINK[29], "listing", "grailed:l4", E4, "text_evidence", 0.6, EVID[1]),
        (LINK[30], "listing", "grailed:l2", E4, "model", 0.7, EVID[2]),
        (LINK[31], "listing", "grailed:l5", E5, "exact_id", 0.9, None),
    ]
    ins("entity_links", link_cols, links)

    doc_cols = ["document_id", "source", "canonical_url", "retrieved_at",
                "document_type", "temporal_role", "text_path", "published_at"]

    def doc(i, source, published):
        return (DOC[i], source, f"https://{source}.example/{i}", _ts(2026, 4, 1),
                "article", "contemporaneous", f"docs/{i}.txt", published)

    ins("cultural_documents", doc_cols, [
        doc(1, "vogue", _ts(2025, 10, 15)),   # prior life for E1 (pre-dormancy)
        doc(2, "blog", _ts(2026, 3, 5)),      # evidence for the l4->FW99 link
        doc(3, "vogue", _ts(2026, 3, 10)),    # E1 mention burst: adoption side
        doc(4, "reddit", _ts(2026, 3, 12)),
        doc(5, "reddit", _ts(2026, 3, 14)),
        doc(6, "vogue", _ts(2026, 3, 20)),    # E2 mentions, current window
        doc(7, "reddit", _ts(2026, 2, 10)),   # E2 mention, prior window
        doc(8, "blog", _ts(2026, 4, 20)),     # after as_of: must never count
    ])

    ins(
        "evidence_spans",
        ["evidence_id", "observation_or_document_id", "quoted_text", "confidence"],
        [
            (EVID[1], DOC[2], "runway FW99 archive piece", 0.8),
            # Points at the observation dated AFTER as_of: the l2->FW99
            # link this span supports must be invisible at the cutoff.
            (EVID[2], OBS[7], "model-matched", 0.7),
            (EVID[3], DOC[1], "controversy coverage", 0.9),
        ],
    )

    ins(
        "capture_runs",
        ["capture_id", "source", "capture_method", "started_at", "access_basis",
         "result_status"],
        # Spelled "Grailed": the dedup identity pass must case-fold this
        # against resale_listings.source = 'grailed'.
        [(CAP1, "Grailed", "http", _ts(2026, 3, 1), "public", "success")],
    )

    obs_cols = ["observation_id", "capture_id", "source_record_id",
                "source_record_type", "observed_at", "content_sha256",
                "raw_json", "canonical_url"]

    def obs(i, record, observed, sha, raw=None, capture=CAP1):
        return (OBS[i], capture, record, "listing", observed, sha, raw,
                f"https://grailed.com/listings/{record}")

    ins("raw_observations", obs_cols, [
        # flat repost path: l8 states it reposts l7.
        obs(1, "l8", _ts(2026, 3, 2), "sha-l8-1", '{"repostId": "l7"}'),
        # nested repost path plus payload/url id disagreement.
        obs(2, "l4", _ts(2026, 3, 12), "sha-l4-1",
            '{"listing": {"repost_id": "l2"}, "listing_id_payload": "l4", '
            '"listing_id_from_url": "l4b"}'),
        # orphan capture run: source must fold to the unknown sentinel.
        obs(3, "l1", _ts(2026, 3, 5), "sha-l1-1", '{"x": 1}', capture=CAP2),
        # redundant pair: same record, same content hash, later loses.
        obs(4, "l9", _ts(2026, 3, 3), "sha-dup"),
        obs(5, "l9", _ts(2026, 3, 22), "sha-dup"),
        # same hash on a DIFFERENT record: only grouped when
        # require_same_record_id is false.
        obs(6, "l10", _ts(2026, 3, 23), "sha-dup"),
        # evidence observation dated after as_of: the l2->FW99 link that
        # rests on it must be invisible at the cutoff.
        obs(7, "l2", _ts(2026, 4, 10), "sha-l2-late"),
    ])

    ins(
        "fashion_relationships",
        ["relationship_id", "subject_entity_id", "predicate", "object_entity_id",
         "evidence_id", "confidence", "valid_from", "valid_to"],
        [
            (REL[1], E1, "resurges_as", E2, EVID[3], 0.9, _ts(2020, 6, 1), None),
            (REL[2], E1, "controversial_for", E3, EVID[3], 0.8, _ts(2025, 11, 1), None),
            (REL[3], E1, "influences", E2, EVID[3], 0.9, _ts(2024, 1, 1), None),
            # expired before as_of: contributes to no 2026 centrality.
            (REL[4], E2, "influences", E3, EVID[3], 0.4, _ts(2024, 1, 1), _ts(2026, 1, 1)),
            (REL[5], E3, "influences", E1, EVID[3], 0.5, None, None),
        ],
    )

    ins(
        "collections",
        ["collection_id", "brand", "collection_label_raw", "year", "season_type"],
        [
            (E4, "acme-archive", "FW99", 1999, "fw"),
            (E5, "nova", "SS24", 2024, "ss"),
        ],
    )

    # signals_daily: two entities over twelve days. E1's sold_volume leads
    # chatter_momentum by exactly two days (the lead/lag target); E2 is
    # constant so corr() is NULL and the HAVING clause must drop it.
    sold_series = [1.0, 2.0, 4.0, 7.0, 11.0, 16.0, 22.0, 29.0, 37.0, 46.0, 56.0, 67.0]
    noise = [0.3, -0.2, 0.4, -0.1, 0.2, -0.3, 0.1, 0.35, -0.15, 0.25, -0.05, 0.15]
    sig_cols = ["entity_id", "region_id", "signal_date", "as_of_at", "grain",
                "active_supply", "sold_volume", "sell_through", "median_sold_price",
                "price_velocity", "ask_sale_spread", "volatility", "term_momentum",
                "chatter_momentum", "breakout_score", "resurgence_score",
                "features_json", "feature_version"]
    sig_rows = []
    for i in range(12):
        day = date(2026, 3, 15 + i)
        as_of_at = datetime(2026, 3, 15 + i, 23, 59, 59, tzinfo=timezone.utc)
        chatter = None if i < 2 else sold_series[i - 2] + noise[i]
        features = (
            '{"price_acceleration": 0.10, "volume_acceleration": 0.20, '
            '"sell_through_delta": 0.05, "term_momentum": 0.15, '
            '"chatter_acceleration": 0.25}'
        )
        if i == 11:
            # Non-numeric component: TRY_CAST semantics say this reads as
            # NULL and coalesces to 0.0. The rewrite must preserve that.
            features = (
                '{"price_acceleration": "not-a-number", '
                '"volume_acceleration": 0.20, "sell_through_delta": 0.05, '
                '"term_momentum": 0.15, "chatter_acceleration": 0.25}'
            )
        sig_rows.append((E1, "global", day, as_of_at, "brand", 5 + i,
                         sold_series[i], 0.4, Decimal("120.00"), 0.01, 0.2, 0.1,
                         0.5, chatter, 0.3, 0.2, features, "v1"))
        sig_rows.append((E2, "global", day, as_of_at, "brand", 9,
                         3.0, 0.5, Decimal("101.00"), 0.02, 0.1, 0.2,
                         0.4, 1.0, 0.1, 0.1,
                         '{"price_acceleration": 0.02, "volume_acceleration": 0.01, '
                         '"sell_through_delta": 0.00, "term_momentum": 0.05, '
                         '"chatter_acceleration": 0.03}', "v1"))
    # A row computed at a LATER cutoff: its signal_date (Mar 27) would win
    # the latest-row pick, but its as_of_at is after AS_OF, so the
    # point-in-time filter must drop it or the golden shifts visibly.
    sig_rows.append((E1, "global", date(2026, 3, 27),
                     datetime(2026, 4, 15, 12, tzinfo=timezone.utc), "brand",
                     99, 999.0, 0.9, Decimal("999.00"), 0.9, 0.9, 0.9, 0.9,
                     999.0, 0.9, 0.9, '{"price_acceleration": 9.9}', "v2"))
    ins("signals_daily", sig_cols, sig_rows)

    # listing_duplicates: written by the dedup passes; created here directly
    # so the census and supply queries see decided and undecided flags.
    dup_cols = ["group_id", "source", "listing_id", "dup_class", "confidence",
                "evidence_json", "decided_by", "decided_at"]
    ins("listing_duplicates", dup_cols, [
        ("00000000-0000-4000-8000-00000000dd01", "grailed", "l8",
         "platform_duplicate", 0.98, '{"reason": "repost"}', "machine",
         _ts(2026, 3, 27)),
        ("00000000-0000-4000-8000-00000000dd02", "grailed", "l4",
         "same_garment", 0.72, '{"reason": "candidate"}', None, None),
        ("00000000-0000-4000-8000-00000000dd03", "grailed", "l5",
         "same_garment", 0.9, '{"reason": "reviewed"}', "human",
         _ts(2026, 3, 28)),
    ])


# Postgres mirror of fmi.dedup.exact.LISTING_DUPLICATES_DDL, temp-scoped.
# The DuckDB DDL spells DOUBLE and JSON, which Postgres does not accept.
LISTING_DUPLICATES_DDL_PG = """
CREATE TEMP TABLE listing_duplicates (
    group_id UUID NOT NULL,
    source TEXT NOT NULL,
    listing_id TEXT NOT NULL,
    dup_class TEXT NOT NULL,
    confidence DOUBLE PRECISION NOT NULL,
    evidence_json JSONB NOT NULL,
    decided_by TEXT,
    decided_at TIMESTAMPTZ
);
"""


# --- canonical value form --------------------------------------------------


def canonicalize(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map driver-native values onto one JSON-stable form.

    Engines legitimately disagree on wire types for the same value (DuckDB
    Decimal vs Postgres float, tz-localized vs UTC datetimes, uuid.UUID vs
    str), so equality is asserted on this canonical form: numbers to
    int/float, temporal values to UTC ISO strings, UUIDs to lowercase
    strings. Unknown types refuse loudly rather than comparing reprs.
    """

    def canon(value: Any) -> Any:
        if value is None or isinstance(value, (bool, int, str)):
            return value
        if isinstance(value, float):
            # IEEE specials round-trip badly through JSON and never compare
            # equal to themselves; a string form keeps them assertable.
            if math.isnan(value):
                return "NaN"
            if math.isinf(value):
                return "Infinity" if value > 0 else "-Infinity"
            return value
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, UUID):
            return str(value)
        raise TypeError(f"no canonical form for {type(value).__name__}: {value!r}")

    return [{k: canon(v) for k, v in row.items()} for row in rows]


def assert_rows_equal(
    expected: list[dict[str, Any]],
    actual: list[dict[str, Any]],
    *,
    ordered: bool = True,
    float_tol: float = 0.0,
) -> None:
    """Compare canonical row lists; float_tol admits engine ulp drift.

    ordered=False sorts both sides on a stable key first: DuckDB and
    Postgres disagree on NULL placement under ORDER BY ... DESC (DuckDB
    defaults NULLS LAST, Postgres NULLS FIRST), which is an ordering
    difference, not a result difference.
    """

    def sort_key(row: dict[str, Any]):
        # Floats are quantized to 9 significant digits in the KEY only:
        # engine ulp drift must not re-pair rows whose keys collide at
        # full precision on one engine but not the other. The value
        # comparison below still runs at full precision / float_tol.
        def keyed(v: Any) -> str:
            if v is None:
                return ""
            if isinstance(v, float) and not isinstance(v, bool):
                return f"float:{v:.9g}"
            return f"{type(v).__name__}:{v}"

        return [(k, keyed(v)) for k, v in sorted(row.items())]

    if not ordered:
        expected = sorted(expected, key=sort_key)
        actual = sorted(actual, key=sort_key)
    assert len(expected) == len(actual), (
        f"row count differs: expected {len(expected)}, got {len(actual)}"
    )
    for i, (exp, act) in enumerate(zip(expected, actual)):
        assert set(exp) == set(act), f"row {i}: columns differ: {set(exp) ^ set(act)}"
        for col in exp:
            e, a = exp[col], act[col]
            if (
                float_tol
                and isinstance(e, (int, float)) and isinstance(a, (int, float))
                and not isinstance(e, bool) and not isinstance(a, bool)
            ):
                if math.isclose(e, a, rel_tol=float_tol, abs_tol=float_tol):
                    continue
            assert e == a, f"row {i}, column {col!r}: expected {e!r}, got {a!r}"


# --- case registry ---------------------------------------------------------


class SqlCase:
    """One template execution: which package loads it, with which binds."""

    def __init__(self, case_id: str, package: str, sql_name: str,
                 binds: Callable[[], dict[str, Any]]):
        self.case_id = case_id
        self.package = package  # "analytics" | "metrics" | "dedup"
        self.sql_name = sql_name
        self.binds = binds


def _metric_binds(metric_name: str, **overrides: Any) -> Callable[[], dict[str, Any]]:
    def build() -> dict[str, Any]:
        from fmi.metrics.definitions import default_params

        return default_params(metric_name, as_of=AS_OF, **overrides)

    return build


_METRIC_NAMES = [
    "Active supply", "Sold volume", "Sell-through", "Median sold price",
    "Price velocity", "Ask–sale spread", "Volatility", "Inventory age",
    "Volume acceleration", "Price acceleration", "Term momentum",
    "Term diffusion", "Collection attribution", "Resurgence score",
    "Breakout score", "Lead/lag", "Controversy-to-adoption lag",
    "Influence centrality",
]


def _metric_slug(name: str) -> str:
    from fmi.metrics.definitions import metric_slug

    return metric_slug(name)


CASES: list[SqlCase] = (
    [
        SqlCase("analytics__listing_prices_ask", "analytics", "listing_prices",
                lambda: {"as_of": AS_OF, "window_start": None,
                         "price_basis": "ask", "base_currency": "USD"}),
        SqlCase("analytics__listing_prices_sold", "analytics", "listing_prices",
                lambda: {"as_of": AS_OF, "window_start": WINDOW_START,
                         "price_basis": "sold", "base_currency": "USD"}),
        SqlCase("analytics__cluster_members", "analytics", "cluster_members",
                lambda: {"as_of": AS_OF}),
        SqlCase("analytics__archive_flags", "analytics", "archive_flags",
                lambda: {"as_of": AS_OF, "min_confidence": 0.0,
                         "archive_before_year": 2005}),
    ]
    + [
        SqlCase(f"metrics__{_metric_slug(name)}", "metrics", _metric_slug(name),
                _metric_binds(name))
        for name in _METRIC_NAMES
    ]
    + [
        SqlCase("metrics__price_acceleration_min2", "metrics", "price_acceleration",
                _metric_binds("Price acceleration", min_sales=2)),
        SqlCase("dedup__relisting_windows", "dedup", "relisting_windows",
                lambda: {"as_of": AS_OF}),
        SqlCase("dedup__duplicate_counts", "dedup", "duplicate_counts",
                lambda: {}),
        SqlCase("dedup__active_supply_dedup", "dedup", "active_supply_dedup",
                lambda: {"as_of": AS_OF,
                         "exclude_classes": ["platform_duplicate", "same_garment"],
                         "require_decided": True}),
        SqlCase("dedup__active_supply_dedup_all", "dedup", "active_supply_dedup",
                lambda: {"as_of": AS_OF,
                         "exclude_classes": ["platform_duplicate", "same_garment"],
                         "require_decided": False}),
        SqlCase("dedup__near_dup_candidates", "dedup", "near_dup_candidates",
                lambda: {"as_of": AS_OF, "statuses": ["active"],
                         "exclude_platform_duplicates": True}),
        SqlCase("dedup__redundant_observations", "dedup", "redundant_observations",
                lambda: {"as_of": AS_OF, "require_same_record_id": True,
                         "unknown_source": "unknown"}),
        SqlCase("dedup__redundant_observations_cross", "dedup",
                "redundant_observations",
                lambda: {"as_of": AS_OF, "require_same_record_id": False,
                         "unknown_source": "unknown"}),
        SqlCase("dedup__listing_identity", "dedup", "listing_identity",
                lambda: {"as_of": AS_OF, "unknown_source": "unknown",
                         "require_observation": True}),
    ]
)


def load_case_sql(case: SqlCase) -> str:
    """Load a case's template exactly the way production code does."""
    if case.package == "analytics":
        from fmi.analytics.clusters import load_sql

        return load_sql(case.sql_name)
    if case.package == "metrics":
        from fmi.metrics.definitions import _read_template

        return _read_template(case.sql_name)
    if case.package == "dedup":
        from fmi.dedup.exact import _repost_id_expression, load_sql

        sql = load_sql(case.sql_name)
        if case.sql_name == "listing_identity":
            sql = sql.replace("{{repost_id_expr}}", _repost_id_expression())
        return sql
    raise ValueError(f"unknown package {case.package!r}")
