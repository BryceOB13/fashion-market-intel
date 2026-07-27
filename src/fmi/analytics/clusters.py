"""Price-cohort clustering for resale listings (Metrics sheet cohorts).

The workbook Metrics sheet gives every price statistic the grain
"cohort x region x period" and requires comparable cohorts before any
median or spread is taken. This module makes that cohort an explicit,
queryable object so the pricing engine in fmi.analytics.pricing can say
which garments are premium and which are value relative to comparable
garments rather than in absolute dollars.

Clustering here needs no embeddings and no scikit-learn. A cohort is a
deterministic composite of the identity attributes the Unified Schema
sheet already normalizes on resale_listings: brand, category,
subcategory, size_normalized and condition_norm (plus an optional decade
for archive-aware cohorts). Deterministic keys are the right default for
this system because they are explainable to a human reviewer, stable
across recomputation, and free of the silent drift a fitted model would
introduce between as-of dates. refine_clusters_kmeans is offered as a
strictly optional second pass and is the only function that needs
scikit-learn.

Point-in-time rule (hard): assign_clusters admits a listing only once it
has been observed at or before the cutoff, so membership and member_count
recomputed at an earlier as-of can never see a later observation. See
sql/cluster_members.sql.

This module also hosts the two shared helpers the analytics package needs
(load_sql, fetch_rows) plus as_of_timestamp, so pricing.py depends on
clustering and not the other way round.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import date, datetime, time, timezone
from importlib import resources
from pathlib import Path
from typing import Any

from fmi.db import qmark

# Sentinel written into a cluster key when an attribute is missing. Folding
# can never produce it (folding maps every non-alphanumeric character to a
# hyphen), so "brand unknown" and a literal brand named "*" cannot collide.
MISSING = "*"

# Fixed namespace for stable_group_id. Never change it: the UUIDs it
# derives are stored in item_clusters.cluster_id and price_tiers.group_id,
# and a new namespace would silently orphan every historical slice.
GROUP_NAMESPACE = uuid.UUID("6f1d3a4c-2b58-5f0e-9c47-8a1e5b6d2f30")

# Attribute fields that make up a cohort key, in key order.
CLUSTER_KEY_FIELDS = (
    "brand",
    "category",
    "subcategory",
    "size_normalized",
    "condition_norm",
    "decade",
)

ITEM_CLUSTERS_DDL = """
CREATE TABLE IF NOT EXISTS item_clusters (
    cluster_id UUID NOT NULL,
    cluster_key VARCHAR NOT NULL,
    source VARCHAR NOT NULL,
    listing_id VARCHAR NOT NULL,
    brand VARCHAR,
    category VARCHAR,
    subcategory VARCHAR,
    size_normalized VARCHAR,
    condition_norm VARCHAR,
    member_count BIGINT NOT NULL,
    assigned_at TIMESTAMPTZ NOT NULL,
    as_of_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (as_of_at, source, listing_id)
);
"""

ITEM_CLUSTER_REFINEMENTS_DDL = """
CREATE TABLE IF NOT EXISTS item_cluster_refinements (
    cluster_id UUID NOT NULL,
    cluster_key VARCHAR NOT NULL,
    source VARCHAR NOT NULL,
    listing_id VARCHAR NOT NULL,
    subcluster_index INTEGER NOT NULL,
    subcluster_center_price DOUBLE,
    listing_price DOUBLE,
    price_basis VARCHAR NOT NULL,
    refined_at TIMESTAMPTZ NOT NULL,
    as_of_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (as_of_at, cluster_id, source, listing_id)
);
"""


def load_sql(name: str) -> str:
    """Read one SQL template from the packaged analytics sql/ directory.

    Templates use qmark placeholders with /*name*/ markers in the style of
    fmi/metrics/sql (see fmi.db.qmark for why); every template takes as_of.
    """
    try:
        candidate = resources.files(__package__) / "sql" / f"{name}.sql"
        return candidate.read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, TypeError):
        path = Path(__file__).parent / "sql" / f"{name}.sql"
        return path.read_text(encoding="utf-8")


def fetch_rows(conn: Any, sql: str, binds: dict[str, Any]) -> list[dict[str, Any]]:
    """Run a parameterized query and return dict rows.

    Callers keep name-keyed binds; fmi.db.qmark threads them into the
    template's positional qmark placeholders, the one placeholder style
    both DuckDB and the Postgres adapter execute.
    """
    return qmark.fetch_rows(conn, sql, binds)


def as_of_timestamp(value: Any) -> datetime:
    """Coerce an as-of input to a timezone-aware UTC cutoff timestamp.

    None means "now" (every stored observation is in scope). A date is
    taken to the end of that day, matching fmi.metrics.signals, so a
    calendar cutoff includes everything observed during the day. A naive
    datetime or ISO string is read as UTC.
    """
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, time(23, 59, 59), tzinfo=timezone.utc)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    raise TypeError(f"unsupported as_of type: {type(value).__name__}")


def fold(value: Any) -> str:
    """Fold one attribute value into a stable cluster-key token.

    The rule, applied in this order: Unicode NFKD decomposition, drop
    combining marks (so "Comme des Garcons" and the accented spelling
    agree), casefold, replace every run of non-alphanumeric characters
    with a single hyphen, strip leading and trailing hyphens. An empty or
    missing value becomes the MISSING sentinel.
    """
    if value is None:
        return MISSING
    decomposed = unicodedata.normalize("NFKD", str(value))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    folded = re.sub(r"[^a-z0-9]+", "-", stripped.casefold()).strip("-")
    return folded or MISSING


def fold_decade(value: Any) -> str:
    """Fold a year or decade label to a decade token such as "1990s".

    Accepts an int year (1998 becomes 1990s), a decade string ("1990s",
    "90s" is rejected as ambiguous) or None. An unparsable value raises
    ValueError rather than silently folding to MISSING, because quietly
    dropping the decade would merge archive and contemporary cohorts.
    """
    if value is None:
        return MISSING
    if isinstance(value, bool):
        raise ValueError("decade must be a year, a decade label or None")
    if isinstance(value, int):
        year = value
    else:
        match = re.search(r"(\d{4})", str(value))
        if match is None:
            raise ValueError(f"cannot read a decade from {value!r}")
        year = int(match.group(1))
    if not 1800 <= year <= 2999:
        raise ValueError(f"decade year out of supported range: {year!r}")
    return f"{(year // 10) * 10}s"


def cluster_key(
    brand: Any,
    category: Any,
    subcategory: Any,
    size_normalized: Any = None,
    condition_norm: Any = None,
    decade: Any = None,
) -> str:
    """Deterministic composite key for one price cohort.

    Implements the Metrics sheet cohort grain: comparable items must group
    before a median or a spread is taken. Two listings share a key when,
    after folding, they agree on brand, category, subcategory, normalized
    size, normalized condition and decade. Any attribute that is missing
    folds to the MISSING sentinel, so "brand unknown" is its own cohort
    rather than being merged into a named brand.

    The returned form is field-prefixed and pipe-separated, for example

        brand=maison-margiela|category=outerwear|subcategory=coat
        |size=m|condition=good|decade=*

    (one line, no spaces). Prefixes make the key self-describing where it
    is surfaced to a human as a cohort label; neither "=" nor "|" can be
    produced by folding, so keys are unambiguous.
    """
    parts = [
        ("brand", fold(brand)),
        ("category", fold(category)),
        ("subcategory", fold(subcategory)),
        ("size", fold(size_normalized)),
        ("condition", fold(condition_norm)),
        ("decade", fold_decade(decade)),
    ]
    return "|".join(f"{name}={token}" for name, token in parts)


def stable_group_id(key: str) -> str:
    """UUIDv5 of a cohort key under the fixed analytics namespace.

    Stable across processes and recomputations, so a cluster keeps its id
    for as long as its key is unchanged.
    """
    return str(uuid.uuid5(GROUP_NAMESPACE, key))


def cluster_key_for_row(row: dict[str, Any], decade: Any = None) -> str:
    """cluster_key built from a resale_listings-shaped mapping."""
    return cluster_key(
        row.get("brand"),
        row.get("category"),
        row.get("subcategory"),
        row.get("size_normalized"),
        row.get("condition_norm"),
        decade,
    )


def assign_clusters(conn: Any, as_of: Any = None, min_members: int = 2) -> int:
    """Materialize item_clusters: one row per listing in a price cohort.

    Reads the point-in-time candidate set from sql/cluster_members.sql,
    folds each listing's identity attributes into a cluster_key, and
    writes one member row per listing carrying its cohort's cluster_id
    (stable UUIDv5 of the key) and member_count.

    min_members is the smallest cohort that is worth pricing: cohorts with
    fewer members than this are not written at all, because a one-listing
    "median" is not a price profile. Pass 1 to keep singletons.

    Point-in-time rule (hard): only observations at or before as_of are
    used, so a listing first observed after as_of is absent and does not
    change any other cohort's member_count. as_of=None means now.

    Returns the number of member rows written. Re-running for the same
    as_of replaces that slice rather than appending duplicates.
    """
    if min_members < 1:
        raise ValueError("min_members must be at least 1")
    as_of_at = as_of_timestamp(as_of)
    rows = fetch_rows(
        conn, load_sql("cluster_members"), {"as_of": as_of_at.isoformat()}
    )

    members: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = cluster_key_for_row(row)
        members.setdefault(key, []).append(row)

    assigned_at = datetime.now(timezone.utc)
    conn.execute(ITEM_CLUSTERS_DDL)
    conn.execute("DELETE FROM item_clusters WHERE as_of_at = ?", [as_of_at])

    insert = (
        "INSERT INTO item_clusters (cluster_id, cluster_key, source, listing_id, "
        "brand, category, subcategory, size_normalized, condition_norm, "
        "member_count, assigned_at, as_of_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    # Member rows accumulate into ONE executemany: per-row execute is a
    # network round trip against Postgres, and the adapter pipelines the
    # batch.
    batch: list[list[Any]] = []
    for key in sorted(members):
        group = members[key]
        member_count = len(group)
        if member_count < min_members:
            continue
        cluster_id = stable_group_id(key)
        for row in group:
            batch.append(
                [
                    cluster_id,
                    key,
                    row["source"],
                    row["listing_id"],
                    row.get("brand"),
                    row.get("category"),
                    row.get("subcategory"),
                    row.get("size_normalized"),
                    row.get("condition_norm"),
                    member_count,
                    assigned_at,
                    as_of_at,
                ]
            )
    if batch:
        conn.executemany(insert, batch)
    return len(batch)


def _require_kmeans() -> Any:
    """Import sklearn KMeans lazily, with an actionable error if absent."""
    try:
        from sklearn.cluster import KMeans
    except ImportError as exc:
        raise ImportError(
            "refine_clusters_kmeans needs scikit-learn, which this project "
            "does not depend on. Install it into the project environment "
            "(python -m pip install scikit-learn) if you want the optional "
            "refinement pass. Every other function in fmi.analytics, "
            "including assign_clusters and the whole pricing-tier engine, "
            "works without it."
        ) from exc
    return KMeans


def refine_clusters_kmeans(
    conn: Any,
    as_of: Any = None,
    n_subclusters: int = 2,
    price_basis: str = "sold",
    base_currency: str = "USD",
    min_members: int = 6,
    random_state: int = 0,
) -> int:
    """Optional second pass: split wide cohorts by price with KMeans.

    Some deterministic cohorts are genuinely bimodal, for example one
    brand + category cohort holding both a mainline and a collaboration
    garment. This pass fits a 1-D KMeans on log price per listing inside
    each cohort that has at least min_members priced listings, and records
    the sub-cluster assignment in item_cluster_refinements. It never
    rewrites item_clusters, so the deterministic assignment stays the
    system of record and this stays advisory.

    scikit-learn is an optional dependency and is imported here, not at
    module import. Without it this function raises ImportError naming the
    install; nothing else in the package is affected.

    Point-in-time rule: prices come from sql/listing_prices.sql, filtered
    to <= as_of, on a single price basis ('sold' from sale_events only, or
    'ask' from active listing_snapshots only). Returns rows written.
    """
    kmeans_cls = _require_kmeans()
    import math

    if price_basis not in ("sold", "ask"):
        raise ValueError("price_basis must be 'sold' or 'ask'")
    if n_subclusters < 2:
        raise ValueError("n_subclusters must be at least 2")
    if min_members < n_subclusters:
        raise ValueError("min_members must be at least n_subclusters")

    as_of_at = as_of_timestamp(as_of)
    rows = fetch_rows(
        conn,
        load_sql("listing_prices"),
        {
            "as_of": as_of_at.isoformat(),
            "window_start": None,
            "price_basis": price_basis,
            "base_currency": base_currency,
        },
    )

    # Mean price per listing, then cohort membership by cluster key.
    per_listing: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        price = row.get("price")
        if price is None or float(price) <= 0:
            continue
        ident = (row["source"], row["listing_id"])
        slot = per_listing.setdefault(
            ident,
            {"row": row, "prices": [], "key": cluster_key_for_row(row)},
        )
        slot["prices"].append(float(price))

    cohorts: dict[str, list[dict[str, Any]]] = {}
    for ident, slot in per_listing.items():
        mean_price = sum(slot["prices"]) / len(slot["prices"])
        cohorts.setdefault(slot["key"], []).append(
            {"source": ident[0], "listing_id": ident[1], "price": mean_price}
        )

    conn.execute(ITEM_CLUSTER_REFINEMENTS_DDL)
    conn.execute(
        "DELETE FROM item_cluster_refinements WHERE as_of_at = ?", [as_of_at]
    )
    insert = (
        "INSERT INTO item_cluster_refinements (cluster_id, cluster_key, source, "
        "listing_id, subcluster_index, subcluster_center_price, listing_price, "
        "price_basis, refined_at, as_of_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    refined_at = datetime.now(timezone.utc)
    # Batched via executemany: per-row execute is a network round trip
    # against Postgres, and the adapter pipelines the batch.
    batch: list[list[Any]] = []
    for key in sorted(cohorts):
        members = sorted(cohorts[key], key=lambda m: (m["price"], m["listing_id"]))
        if len(members) < min_members:
            continue
        features = [[math.log(m["price"])] for m in members]
        k = min(n_subclusters, len(members))
        model = kmeans_cls(n_clusters=k, n_init=10, random_state=random_state)
        labels = model.fit_predict(features)
        centers = [math.exp(float(c[0])) for c in model.cluster_centers_]
        cluster_id = stable_group_id(key)
        for member, label in zip(members, labels):
            index = int(label)
            batch.append(
                [
                    cluster_id,
                    key,
                    member["source"],
                    member["listing_id"],
                    index,
                    centers[index],
                    member["price"],
                    price_basis,
                    refined_at,
                    as_of_at,
                ]
            )
    if batch:
        conn.executemany(insert, batch)
    return len(batch)
