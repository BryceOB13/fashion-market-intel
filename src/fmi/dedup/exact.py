"""Deterministic duplicate detection: redundant observations and platform duplicates.

Two of the four duplicate classes this package distinguishes are decidable
from source evidence alone, with no scoring, and both live here. They are
deliberately kept apart because they mean different things and have
different downstream consequences:

1. REDUNDANT OBSERVATION (dup_class 'redundant_observation'). The same
   source record observed twice with byte-identical normalized content, so
   the two rows carry the same content_sha256. This is a capture-layer
   fact, not a supply fact: the listing exists once, and the second
   observation adds no information. The first observation (earliest
   observed_at) is kept and every later one is flagged. Collection
   Standard step 8 makes content_sha256 the payload identity, and step 15
   makes an identical hash the expected outcome of a consistency
   recapture, so a hash repeat is normal and must not inflate anything.
   is_redundant_observation() is the write-time guard that stops a second
   snapshot from ever being written (fmi.capture.hitl already applies the
   same rule for human handovers).

2. PLATFORM DUPLICATE (dup_class 'platform_duplicate'). One platform
   listing that this warehouse holds under more than one identity, either
   because it is reachable by several URLs (tracking parameters, trailing
   slash, WWW or mobile host, http versus https) or because the platform
   itself re-posted it under a new id and says so in its payload (Grailed
   exposes repostId, and fmi.capture.adapters.grailed already records the
   payload-versus-URL id mismatch it implies). These are the rows that
   must not be counted twice in an active-supply census.

The two remaining classes need similarity scoring and live in
fmi.dedup.near: SAME GARMENT, DIFFERENT LISTING (within or across
sources) and RELISTING CHAIN (one item disappearing and reappearing).

Nothing here deletes anything. Every decision is written to the
listing_duplicates table as a flag carrying its evidence, its confidence
and who decided it, so a supply count can exclude a duplicate with an
anti-join while the underlying observation, listing and snapshot rows stay
exactly as captured. Re-running a pass replaces only the derived flag rows
of the class it recomputes.

Hard rule inherited from the workbook and re-stated because this module is
where it is easiest to break: a duplicate, a delisting or a re-post is
NEVER evidence of a sale. Asks, market quotes, listing supply and explicit
sales stay separate facts.
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from importlib import resources
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fmi.db import qmark

# --- versioning ------------------------------------------------------------

# Bump when a rule, threshold or key format below changes. It is written
# into decided_by on every machine decision so a stored flag can always be
# traced to the logic that produced it (Collection Standard step 17,
# change control).
DEDUP_VERSION = "2026.07.0"

# Fixed namespace for group_id. Never change it: the UUIDv5 values it
# derives are stored in listing_duplicates.group_id, and a new namespace
# would silently orphan every historical duplicate group.
DEDUP_NAMESPACE = uuid.UUID("b3a7e9c1-5d42-5a8f-9e16-7c0d4b2f8a35")


# --- duplicate classes -----------------------------------------------------

DUP_CLASS_REDUNDANT_OBSERVATION = "redundant_observation"
DUP_CLASS_PLATFORM_DUPLICATE = "platform_duplicate"
DUP_CLASS_SAME_GARMENT = "same_garment"
DUP_CLASS_RELISTING_CHAIN = "relisting_chain"

# All four classes, in the order they are described in the module
# docstring. Kept as an explicit tuple so a typo in a dup_class string
# fails loudly in write_duplicate_rows rather than creating a silent
# fifth class no downstream query knows about.
DUP_CLASSES: tuple[str, ...] = (
    DUP_CLASS_REDUNDANT_OBSERVATION,
    DUP_CLASS_PLATFORM_DUPLICATE,
    DUP_CLASS_SAME_GARMENT,
    DUP_CLASS_RELISTING_CHAIN,
)

# Classes whose flagged member is a LISTING that would otherwise be
# counted twice in a supply census. 'redundant_observation' is absent on
# purpose: it flags a repeated observation of one listing, which never
# changed the listing count in the first place.
SUPPLY_EXCLUDED_DUP_CLASSES: tuple[str, ...] = (
    DUP_CLASS_PLATFORM_DUPLICATE,
    DUP_CLASS_SAME_GARMENT,
    DUP_CLASS_RELISTING_CHAIN,
)

# decided_by values. A machine decision names the pass and the version.
# decided_by IS NULL means "candidate, pending human review" (Collection
# Standard step 16), and an undecided candidate is never excluded from a
# supply count.
DECIDED_BY_REDUNDANT_OBSERVATION = f"dedup.exact.redundant_observation@{DEDUP_VERSION}"
DECIDED_BY_PLATFORM_DUPLICATE = f"dedup.exact.platform_duplicate@{DEDUP_VERSION}"

# Confidence of the deterministic decisions. A shared canonical URL is an
# identity fact about one page, so it is certain. An explicit repost id is
# the platform's own statement and is held marginally below 1.0 because
# the two records can carry genuinely different content (a re-post may be
# re-photographed or re-priced) even though they are the same platform
# listing lineage.
CONFIDENCE_SAME_CANONICAL_URL = 1.0
CONFIDENCE_SAME_LISTING_ID = 1.0
CONFIDENCE_EXPLICIT_REPOST = 0.99
CONFIDENCE_REDUNDANT_OBSERVATION = 1.0


# --- URL canonicalization parameters ---------------------------------------

# Scheme every canonical key is expressed in, so an http URL and an https
# URL for the same page produce one key.
CANONICAL_SCHEME = "https"

# Host prefixes that address the same content as the bare host.
STRIPPED_HOST_PREFIXES: tuple[str, ...] = ("www.", "m.")

# Ports that are implied by the scheme and therefore carry no identity.
DEFAULT_PORTS: Mapping[str, str] = {"http": "80", "https": "443"}

# Query parameters that carry campaign, referral or session attribution
# rather than content identity. Stripped before keying. Documented and
# versioned rather than magic: canonicalize_url takes overrides.
TRACKING_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "fbclid",
        "gclid",
        "gbraid",
        "wbraid",
        "msclkid",
        "yclid",
        "ttclid",
        "twclid",
        "igshid",
        "srsltid",
        "mkt_tok",
        "_branch_match_id",
        "ref",
        "referrer",
        "referral_code",
        "share_id",
        "shared_via",
        "campaign",
        "source",
        "medium",
        "sid",
        "si",
    }
)

# Prefixes covering whole families of tracking parameters (utm_source,
# utm_campaign, pk_kwd and so on).
TRACKING_QUERY_PARAM_PREFIXES: tuple[str, ...] = ("utm_", "pk_", "mc_", "at_")

# JSON paths, in precedence order, at which a source payload states that
# this listing is a re-post of an earlier one. Grailed's listing payload
# uses repostId; the adapters also record the payload id and the URL id
# separately, whose disagreement is the same fact seen from the URL side.
REPOST_ID_JSON_PATHS: tuple[str, ...] = (
    "$.repostId",
    "$.repost_id",
    "$.repostOf",
    "$.repost_of",
    "$.original_listing_id",
    "$.listing.repostId",
    "$.listing.repost_id",
)

# JSON paths for the payload-side and URL-side listing ids recorded by
# fmi.capture.adapters.grailed when a listing appears reposted.
PAYLOAD_LISTING_ID_JSON_PATH = "$.listing_id_payload"
URL_LISTING_ID_JSON_PATH = "$.listing_id_from_url"

# Written into source when an observation's capture run is missing, so a
# NOT NULL flag row can still be produced rather than dropping evidence.
UNKNOWN_SOURCE = "unknown"

# Default for dedupe_observations: two observations with the same content
# hash are only redundant when they are observations OF THE SAME source
# record. Two different records that happen to hash alike (an empty page,
# a shared placeholder) are a capture problem, not one listing.
REQUIRE_SAME_RECORD_ID_DEFAULT = True


# --- the flag table --------------------------------------------------------

# Materialized duplicate flags. One row per DUPLICATE member; the member
# that is kept is named inside evidence_json rather than stored as a row,
# so "exclude the duplicates" is a plain anti-join and the survivor is
# never accidentally excluded with them.
#
# No primary key on purpose: one listing can legitimately carry several
# duplicate facts (a platform duplicate that is also a same-garment
# candidate against a third listing), and a redundant-observation row
# repeats per redundant observation of the same listing. Idempotency comes
# from replacing a whole dup_class slice, see write_duplicate_rows.
LISTING_DUPLICATES_DDL = """
CREATE TABLE IF NOT EXISTS listing_duplicates (
    group_id UUID NOT NULL,
    source VARCHAR NOT NULL,
    listing_id VARCHAR NOT NULL,
    dup_class VARCHAR NOT NULL,
    confidence DOUBLE NOT NULL,
    evidence_json JSON NOT NULL,
    decided_by VARCHAR,
    decided_at TIMESTAMPTZ
);
"""


@dataclass(frozen=True)
class DuplicateRow:
    """One listing_duplicates row: a flagged duplicate plus its evidence."""

    group_id: str
    source: str
    listing_id: str
    dup_class: str
    confidence: float
    evidence: dict[str, Any]
    decided_by: str | None = None
    decided_at: datetime | None = None

    @property
    def pending_review(self) -> bool:
        """True when no decider has accepted this flag yet."""
        return self.decided_by is None


@dataclass
class DedupeReport:
    """Outcome of one deduplication pass over one duplicate class."""

    dup_class: str
    scanned: int = 0
    groups: int = 0
    flagged: int = 0
    kept: int = 0
    persisted: int = 0
    comparisons: int = 0
    notes: list[str] = field(default_factory=list)
    rows: list[DuplicateRow] = field(default_factory=list)

    @property
    def duplicate_observation_ids(self) -> list[str]:
        """Observation ids flagged redundant, in flag order.

        Only populated for the redundant-observation pass, where the
        observation id lives in the evidence rather than in a column.
        """
        out: list[str] = []
        for row in self.rows:
            observation_id = row.evidence.get("observation_id")
            if observation_id is not None:
                out.append(str(observation_id))
        return out


# --- small shared helpers --------------------------------------------------


def fold_text(value: Any) -> str:
    """Casefold, strip accents, collapse every other character to a space.

    The same folding fmi.linking uses, so a key built here and a key built
    there agree on what "the same text" means.
    """
    if value is None:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(value))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    folded = re.sub(r"[^a-z0-9]+", " ", stripped.casefold())
    return re.sub(r"\s+", " ", folded).strip()


def fold_key(value: Any) -> str:
    """Fold to a compact key token: folded text with spaces as hyphens."""
    return fold_text(value).replace(" ", "-")


def stable_group_id(key: str) -> str:
    """UUIDv5 of a duplicate-group key under the fixed dedup namespace."""
    return str(uuid.uuid5(DEDUP_NAMESPACE, key))


def as_of_timestamp(value: Any = None) -> datetime:
    """Coerce an as-of input to a timezone-aware UTC cutoff.

    None means now (every stored observation is in scope). A date is taken
    to the end of that day, matching fmi.analytics and fmi.metrics, so an
    as-of expressed as a day never truncates that day's observations.
    """
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, time(23, 59, 59), tzinfo=timezone.utc)
    if isinstance(value, str):
        return as_of_timestamp(datetime.fromisoformat(value))
    raise TypeError(f"unsupported as_of type: {type(value)!r}")


def load_sql(name: str) -> str:
    """Read one SQL template from the packaged dedup sql/ directory.

    Templates use qmark placeholders with /*name*/ markers (fmi.db.qmark),
    the one placeholder style both DuckDB and the Postgres adapter run.
    """
    try:
        candidate = resources.files(__package__) / "sql" / f"{name}.sql"
        return candidate.read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, TypeError):
        path = Path(__file__).parent / "sql" / f"{name}.sql"
        return path.read_text(encoding="utf-8")


def fetch_rows(conn: Any, sql: str, binds: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Run a parameterized query and return dict rows.

    Name-keyed binds are threaded into positional qmark placeholders by
    fmi.db.qmark, which refuses missing or unused names loudly.
    """
    return qmark.fetch_rows(conn, sql, dict(binds))


def _repost_id_expression(paths: Sequence[str] = REPOST_ID_JSON_PATHS) -> str:
    """COALESCE over the documented repost-id JSON paths.

    Built here rather than hardcoded in the SQL file so REPOST_ID_JSON_PATHS
    stays the single place a new source's repost field is added. The paths
    are module constants, never caller input.

    Emits chained -> / ->> operators rather than json_extract_string
    because the operators are the JSON access syntax DuckDB (JSON) and
    PostgreSQL (JSONB) share; json_extract_string is DuckDB-only.
    """
    parts = []
    for path in paths:
        if not path.startswith("$."):
            raise ValueError(f"repost path must start with '$.': {path!r}")
        keys = path[2:].split(".")
        expr = "o.raw_json"
        for key in keys[:-1]:
            expr += f" -> '{key}'"
        expr += f" ->> '{keys[-1]}'"
        parts.append(expr)
    return "coalesce(\n            " + ",\n            ".join(parts) + "\n        )"


# --- URL and listing identity ---------------------------------------------


def canonicalize_url(
    url: Any,
    tracking_params: Iterable[str] = TRACKING_QUERY_PARAMS,
    tracking_prefixes: Sequence[str] = TRACKING_QUERY_PARAM_PREFIXES,
    canonical_scheme: str = CANONICAL_SCHEME,
    stripped_host_prefixes: Sequence[str] = STRIPPED_HOST_PREFIXES,
) -> str:
    """Reduce a listing URL to a comparable identity string.

    Applied, in order: scheme folded to canonical_scheme (an http and an
    https URL address one page); host lowercased with a default port and a
    stripped_host_prefixes prefix removed (www and the mobile host serve
    the same listing); fragment dropped; tracking query parameters removed
    and the survivors sorted so parameter order stops mattering; duplicate
    slashes collapsed and a trailing slash removed.

    Returns "" for an empty or unusable input, which callers treat as
    "no URL identity available" rather than as a key.
    """
    text = "" if url is None else str(url).strip()
    if not text:
        return ""
    if "//" not in text.split("?", 1)[0][:8]:
        # Scheme-relative or bare host: give urlsplit something to parse.
        text = f"{canonical_scheme}://{text.lstrip('/')}"
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    for prefix in stripped_host_prefixes:
        if host.startswith(prefix) and len(host) > len(prefix):
            host = host[len(prefix) :]
            break
    netloc = host
    port = parts.port
    if port is not None and str(port) != DEFAULT_PORTS.get(parts.scheme.lower(), ""):
        netloc = f"{host}:{port}"

    drop = {name.lower() for name in tracking_params}
    kept: list[tuple[str, str]] = []
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        lowered = name.lower()
        if lowered in drop or lowered.startswith(tuple(tracking_prefixes)):
            continue
        kept.append((name, value))
    query = urlencode(sorted(kept))

    path = re.sub(r"/{2,}", "/", parts.path)
    if len(path) > 1:
        path = path.rstrip("/")

    return urlunsplit((canonical_scheme, netloc, path, query, ""))


def canonical_listing_key(
    source: Any,
    listing_id: Any = None,
    url: Any = None,
) -> str:
    """Stable identity key for one platform listing.

    The key is the folded source plus the strongest identity available:
    the native listing id when the source supplies one, otherwise the
    canonicalized URL. Both forms are prefixed ("id:" / "url:") so an id
    that happens to look like a URL cannot collide with a URL.

    URL variants collapse: tracking parameters, trailing slash, WWW or
    mobile host, host casing and http versus https all produce the same
    key, whether the key is built from the URL or merely carries it.

    Raises ValueError when neither a listing id nor a usable URL is
    supplied, because a listing with no identity must not be silently
    grouped with other identity-less rows.
    """
    folded_source = fold_key(source)
    if not folded_source:
        raise ValueError("canonical_listing_key requires a source")
    folded_id = fold_key(listing_id) if listing_id is not None else ""
    if folded_id:
        return f"{folded_source}|id:{folded_id}"
    canonical = canonicalize_url(url)
    if canonical:
        return f"{folded_source}|url:{canonical}"
    raise ValueError(
        "canonical_listing_key needs a listing_id or a usable url "
        f"(source={source!r}, listing_id={listing_id!r}, url={url!r})"
    )


# --- the flag store --------------------------------------------------------


def ensure_duplicates_table(conn: Any) -> None:
    """Create listing_duplicates if it does not exist. Idempotent."""
    conn.execute(LISTING_DUPLICATES_DDL)


def write_duplicate_rows(
    conn: Any,
    rows: Sequence[DuplicateRow],
    replace_classes: Sequence[str] | None = None,
) -> int:
    """Insert duplicate flags, optionally replacing a class slice first.

    replace_classes names the dup_class values whose existing flags are
    deleted before inserting, which makes a re-run idempotent instead of
    accumulating copies. It defaults to the classes present in rows. Pass
    an empty sequence to append without deleting.

    Only derived flag rows are ever deleted here. No observation, listing
    or snapshot row is touched by this module at all.
    """
    ensure_duplicates_table(conn)
    for row in rows:
        if row.dup_class not in DUP_CLASSES:
            raise ValueError(
                f"unknown dup_class {row.dup_class!r}; expected one of {DUP_CLASSES}"
            )
    classes = (
        sorted({row.dup_class for row in rows})
        if replace_classes is None
        else list(replace_classes)
    )
    for dup_class in classes:
        conn.execute("DELETE FROM listing_duplicates WHERE dup_class = ?", [dup_class])
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO listing_duplicates (group_id, source, listing_id, dup_class, "
        "confidence, evidence_json, decided_by, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            [
                row.group_id,
                row.source,
                row.listing_id,
                row.dup_class,
                float(row.confidence),
                json.dumps(row.evidence, sort_keys=True, default=str),
                row.decided_by,
                row.decided_at,
            ]
            for row in rows
        ],
    )
    return len(rows)


# --- class 1: redundant observation ---------------------------------------


def is_redundant_observation(
    conn: Any,
    content_sha256: str,
    source_record_id: str | None = None,
) -> str | None:
    """Write-time guard: the observation_id already holding this content.

    Returns the earliest existing observation_id with this content hash,
    or None when the content is new. A caller that gets an id back must
    not write a second observation or a second snapshot; the correct
    record of the repeat is a skipped capture run, exactly as
    fmi.capture.hitl.ingest_page does for human handovers.
    """
    if not content_sha256:
        return None
    sql = (
        "SELECT CAST(observation_id AS VARCHAR) FROM raw_observations "
        "WHERE content_sha256 = ?"
    )
    params: list[Any] = [content_sha256]
    if source_record_id is not None:
        sql += " AND source_record_id = ?"
        params.append(source_record_id)
    sql += " ORDER BY observed_at, observation_id LIMIT 1"
    found = conn.execute(sql, params).fetchone()
    return None if found is None else str(found[0])


def dedupe_observations(
    conn: Any,
    as_of: Any = None,
    require_same_record_id: bool = REQUIRE_SAME_RECORD_ID_DEFAULT,
    persist: bool = True,
) -> DedupeReport:
    """Flag repeated observations of identical content (class 1).

    Groups raw_observations by content_sha256 (and by source_record_id
    unless require_same_record_id is False), keeps the earliest observed_at
    in each group as the surviving observation, and flags every later one
    as 'redundant_observation'. Ties on observed_at break on
    observation_id, so the survivor is deterministic across runs.

    Point-in-time: only observations at or before as_of are considered, so
    replaying an earlier cutoff can never let a later observation decide
    which row survives.

    Nothing is deleted. The report lists the flagged observation ids, and
    is_redundant_observation is the guard that keeps the next capture from
    writing a second snapshot in the first place.
    """
    ensure_duplicates_table(conn)
    cutoff = as_of_timestamp(as_of)
    rows = fetch_rows(
        conn,
        load_sql("redundant_observations"),
        {
            "as_of": cutoff.isoformat(),
            "require_same_record_id": bool(require_same_record_id),
            "unknown_source": UNKNOWN_SOURCE,
        },
    )
    scanned = conn.execute(
        "SELECT count(*) FROM raw_observations WHERE observed_at <= ?", [cutoff]
    ).fetchone()[0]

    decided_at = datetime.now(timezone.utc)
    flags: list[DuplicateRow] = []
    groups: set[str] = set()
    kept = 0
    for row in rows:
        group_key = (
            f"{DUP_CLASS_REDUNDANT_OBSERVATION}|{row['content_sha256']}"
            f"|{row['record_scope']}"
        )
        group_id = stable_group_id(group_key)
        groups.add(group_id)
        if row["rn"] == 1:
            kept += 1
            continue
        flags.append(
            DuplicateRow(
                group_id=group_id,
                source=row["source"] or UNKNOWN_SOURCE,
                listing_id=str(row["source_record_id"]),
                dup_class=DUP_CLASS_REDUNDANT_OBSERVATION,
                confidence=CONFIDENCE_REDUNDANT_OBSERVATION,
                evidence={
                    "reason": "content_sha256_match",
                    "content_sha256": row["content_sha256"],
                    "observation_id": row["observation_id"],
                    "observed_at": row["observed_at"],
                    "kept_observation_id": row["kept_observation_id"],
                    "kept_observed_at": row["kept_observed_at"],
                    "group_size": row["group_size"],
                    "source_record_type": row["source_record_type"],
                    "url": row["url"],
                    "note": (
                        "Identical normalized payload already observed; the "
                        "earliest observation is kept and no second snapshot "
                        "should be written for this repeat."
                    ),
                },
                decided_by=DECIDED_BY_REDUNDANT_OBSERVATION,
                decided_at=decided_at,
            )
        )

    report = DedupeReport(
        dup_class=DUP_CLASS_REDUNDANT_OBSERVATION,
        scanned=int(scanned),
        groups=len(groups),
        flagged=len(flags),
        kept=kept,
        rows=flags,
    )
    if not require_same_record_id:
        report.notes.append(
            "grouped on content_sha256 alone; two different source records "
            "with one hash were treated as the same content"
        )
    if persist:
        report.persisted = write_duplicate_rows(
            conn, flags, replace_classes=[DUP_CLASS_REDUNDANT_OBSERVATION]
        )
    return report


# --- class 2: platform duplicate ------------------------------------------


class _UnionFind:
    """Minimal union-find over listing nodes.

    Groups are built from edges produced by SQL groupings, so the number
    of edges is linear in the number of listings and no pair of listings
    is ever compared here.
    """

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def add(self, node: str) -> None:
        self._parent.setdefault(node, node)

    def find(self, node: str) -> str:
        self.add(node)
        root = node
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[node] != root:
            self._parent[node], node = root, self._parent[node]
        return root

    def union(self, left: str, right: str) -> None:
        left_root, right_root = self.find(left), self.find(right)
        if left_root != right_root:
            self._parent[max(left_root, right_root)] = min(left_root, right_root)

    def groups(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for node in self._parent:
            out.setdefault(self.find(node), []).append(node)
        return {root: sorted(members) for root, members in out.items()}


def _node(source: Any, listing_id: Any) -> str:
    """Node label for the union-find: the untouched source and listing id."""
    return f"{source}␟{listing_id}"


def _unnode(node: str) -> tuple[str, str]:
    source, _, listing_id = node.partition("␟")
    return source, listing_id


def dedupe_platform_duplicates(
    conn: Any,
    as_of: Any = None,
    persist: bool = True,
    require_observation: bool = True,
) -> DedupeReport:
    """Flag one platform listing held under several identities (class 2).

    Edges, all deterministic, are drawn between (source, listing_id) rows:

    - shared canonical URL: two rows whose canonical_url canonicalizes to
      the same string are one page reached two ways (tracking parameters,
      trailing slash, WWW or mobile host, http versus https);
    - shared folded listing id: the same native id recorded under two
      spellings of the source, for example "Grailed" and "grailed";
    - explicit re-post: a payload that states repostId (or an adapter-
      recorded payload-versus-URL id disagreement) links the new id to the
      id it replaced.

    Connected components are then formed with union-find, so no pair of
    listings is ever compared. In each component the earliest first
    observation survives and the rest are flagged; a member's confidence
    is the weakest edge that put it in the group.

    A re-post is a supply identity fact only. It is never evidence that
    the earlier listing sold.
    """
    ensure_duplicates_table(conn)
    cutoff = as_of_timestamp(as_of)
    sql = load_sql("listing_identity").replace(
        "{{repost_id_expr}}", _repost_id_expression()
    )
    rows = fetch_rows(
        conn,
        sql,
        {
            "as_of": cutoff.isoformat(),
            "unknown_source": UNKNOWN_SOURCE,
            "require_observation": bool(require_observation),
        },
    )

    by_node: dict[str, dict[str, Any]] = {}
    url_key_members: dict[str, list[str]] = {}
    id_key_members: dict[str, list[str]] = {}
    union = _UnionFind()
    # edge reasons per node: node -> list of (reason, confidence, detail)
    edges: dict[str, list[tuple[str, float, str]]] = {}
    notes: list[str] = []

    def add_edge(
        left: str, right: str, reason: str, confidence: float, detail: str
    ) -> None:
        union.union(left, right)
        for node in (left, right):
            edges.setdefault(node, []).append((reason, confidence, detail))

    for row in rows:
        node = _node(row["source"], row["listing_id"])
        by_node[node] = row
        union.add(node)
        canonical = canonicalize_url(row.get("canonical_url"))
        row["canonical_url_normalized"] = canonical
        if canonical:
            # listing_id is withheld on purpose: this key must express URL
            # identity alone, so two rows filed under different ids that
            # resolve to one page collapse onto one key.
            url_key_members.setdefault(
                canonical_listing_key(row["source"], None, row["canonical_url"]), []
            ).append(node)
        try:
            id_key = canonical_listing_key(row["source"], row["listing_id"])
        except ValueError:
            id_key = ""
        row["canonical_listing_key"] = id_key or None
        if id_key:
            id_key_members.setdefault(id_key, []).append(node)

    for key, members in url_key_members.items():
        for other in members[1:]:
            add_edge(members[0], other, "shared_canonical_url", CONFIDENCE_SAME_CANONICAL_URL, key)
    for key, members in id_key_members.items():
        for other in members[1:]:
            add_edge(members[0], other, "shared_listing_id", CONFIDENCE_SAME_LISTING_ID, key)

    for node, row in list(by_node.items()):
        candidates: list[tuple[str, Any]] = [("repost_id", row.get("repost_id"))]
        payload_id = row.get("payload_listing_id")
        url_id = row.get("url_listing_id")
        if payload_id and url_id and str(payload_id) != str(url_id):
            other_id = url_id if str(payload_id) == str(row["listing_id"]) else payload_id
            candidates.append(("payload_url_id_mismatch", other_id))
        for reason, other_id in candidates:
            if not other_id or str(other_id) == str(row["listing_id"]):
                continue
            other_node = _node(row["source"], str(other_id))
            if other_node not in by_node:
                notes.append(
                    f"{reason} on {row['source']}:{row['listing_id']} points at "
                    f"listing {other_id}, which is not captured; no group formed"
                )
                continue
            add_edge(
                node,
                other_node,
                reason,
                CONFIDENCE_EXPLICIT_REPOST,
                f"{row['source']}:{other_id}",
            )

    decided_at = datetime.now(timezone.utc)
    flags: list[DuplicateRow] = []
    group_count = 0
    kept = 0
    for members in union.groups().values():
        if len(members) < 2:
            continue
        group_count += 1

        def sort_key(node: str) -> tuple[Any, ...]:
            row = by_node[node]
            first_observed = row.get("first_observed_at")
            return (
                first_observed is None,
                first_observed or datetime.max.replace(tzinfo=timezone.utc),
                row["source"],
                str(row["listing_id"]),
            )

        ordered = sorted(members, key=sort_key)
        canonical_node = ordered[0]
        canonical_row = by_node[canonical_node]
        group_key = "|".join(
            [DUP_CLASS_PLATFORM_DUPLICATE] + sorted(members)
        )
        group_id = stable_group_id(group_key)
        kept += 1
        for node in ordered[1:]:
            row = by_node[node]
            node_edges = edges.get(node, [])
            reasons = sorted({reason for reason, _, _ in node_edges})
            confidence = min((conf for _, conf, _ in node_edges), default=CONFIDENCE_SAME_CANONICAL_URL)
            source, listing_id = _unnode(node)
            flags.append(
                DuplicateRow(
                    group_id=group_id,
                    source=source,
                    listing_id=listing_id,
                    dup_class=DUP_CLASS_PLATFORM_DUPLICATE,
                    confidence=confidence,
                    evidence={
                        "reasons": reasons,
                        "edge_details": sorted({detail for _, _, detail in node_edges}),
                        "canonical_member": f"{canonical_row['source']}:{canonical_row['listing_id']}",
                        "canonical_listing_key": canonical_row.get("canonical_listing_key"),
                        "canonical_url_normalized": row.get("canonical_url_normalized"),
                        "canonical_url_raw": row.get("canonical_url"),
                        "first_observed_at": row.get("first_observed_at"),
                        "group_members": [
                            f"{by_node[m]['source']}:{by_node[m]['listing_id']}"
                            for m in ordered
                        ],
                        "note": (
                            "Same platform listing under another identity. Supply "
                            "counts must count this group once. A re-post is not a "
                            "sale."
                        ),
                    },
                    decided_by=DECIDED_BY_PLATFORM_DUPLICATE,
                    decided_at=decided_at,
                )
            )

    report = DedupeReport(
        dup_class=DUP_CLASS_PLATFORM_DUPLICATE,
        scanned=len(rows),
        groups=group_count,
        flagged=len(flags),
        kept=kept,
        notes=notes,
        rows=flags,
    )
    if persist:
        report.persisted = write_duplicate_rows(
            conn, flags, replace_classes=[DUP_CLASS_PLATFORM_DUPLICATE]
        )
    return report


# --- reporting and supply counting ----------------------------------------


def dedupe_report(conn: Any) -> dict[str, dict[str, Any]]:
    """Counts per duplicate class from the materialized flags.

    Keys are the four dup_class values; every class is present even when
    it has no rows, so a caller can tell "no duplicates of this kind" from
    "this class was never computed" by reading computed_rows.
    """
    ensure_duplicates_table(conn)
    rows = fetch_rows(conn, load_sql("duplicate_counts"), {})
    by_class = {row["dup_class"]: row for row in rows}
    out: dict[str, dict[str, Any]] = {}
    for dup_class in DUP_CLASSES:
        row = by_class.get(dup_class)
        out[dup_class] = {
            "flagged_rows": int(row["flagged_rows"]) if row else 0,
            "groups": int(row["groups"]) if row else 0,
            "listings": int(row["listings"]) if row else 0,
            "decided_rows": int(row["decided_rows"]) if row else 0,
            "pending_review_rows": int(row["pending_review_rows"]) if row else 0,
            "min_confidence": float(row["min_confidence"]) if row else None,
            "max_confidence": float(row["max_confidence"]) if row else None,
            "excluded_from_supply": dup_class in SUPPLY_EXCLUDED_DUP_CLASSES,
        }
    out["_totals"] = {
        "flagged_rows": sum(v["flagged_rows"] for v in out.values()),
        "pending_review_rows": sum(v["pending_review_rows"] for v in out.values()),
        "is_sale_evidence": False,
        "note": (
            "Duplicate flags describe listing identity and supply only. A "
            "delisting, a re-post or a relisting chain is never evidence of a "
            "sale; sales come only from sale_events or an explicit sold status."
        ),
    }
    return out


def flag_all_duplicates(
    conn: Any,
    as_of: Any = None,
    near_params: Any = None,
    relisting_params: Any = None,
) -> dict[str, DedupeReport]:
    """Run all four duplicate classes in order and write their flags.

    Order matters: platform duplicates run before the same-garment sweep so
    an identity collision is not rediscovered as a similarity match, and
    the same-garment sweep runs before chains only for reporting tidiness.

    Nothing is merged and nothing is deleted. Same-garment pairs below the
    auto-link threshold and every relisting chain stay candidates with
    decided_by NULL, awaiting human QA.
    """
    from fmi.dedup import near  # local import: near depends on this module

    reports: dict[str, DedupeReport] = {}
    reports[DUP_CLASS_REDUNDANT_OBSERVATION] = dedupe_observations(conn, as_of=as_of)
    reports[DUP_CLASS_PLATFORM_DUPLICATE] = dedupe_platform_duplicates(
        conn, as_of=as_of
    )
    sweep = near.find_near_duplicates(
        conn, as_of=as_of, params=near_params or near.DEFAULT_NEAR_PARAMS
    )
    reports[DUP_CLASS_SAME_GARMENT] = near.persist_near_duplicates(
        conn, sweep, params=near_params or near.DEFAULT_NEAR_PARAMS
    )
    chains = near.find_relisting_chains(
        conn, as_of=as_of, params=relisting_params or near.DEFAULT_RELISTING_PARAMS
    )
    reports[DUP_CLASS_RELISTING_CHAIN] = near.persist_relisting_chains(conn, chains)
    return reports


def active_supply_counts(
    conn: Any,
    as_of: Any = None,
    exclude_classes: Sequence[str] = SUPPLY_EXCLUDED_DUP_CLASSES,
    require_decided: bool = True,
) -> dict[str, int]:
    """Active listing supply, counted naively and with duplicates excluded.

    Returns naive_active_listings (one per source + listing_id whose
    latest snapshot at or before as_of is active), deduped_active_listings
    (the same set minus listings carrying a duplicate flag in
    exclude_classes) and excluded_listings.

    require_decided keeps undecided candidates in the count: a
    same-garment pair awaiting human review is not yet a reason to drop
    supply (Collection Standard step 16). Pass False to see the effect of
    accepting every candidate.
    """
    ensure_duplicates_table(conn)
    cutoff = as_of_timestamp(as_of)
    rows = fetch_rows(
        conn,
        load_sql("active_supply_dedup"),
        {
            "as_of": cutoff.isoformat(),
            "exclude_classes": list(exclude_classes),
            "require_decided": bool(require_decided),
        },
    )
    row = rows[0] if rows else {}
    return {
        "naive_active_listings": int(row.get("naive_active_listings") or 0),
        "deduped_active_listings": int(row.get("deduped_active_listings") or 0),
        "excluded_listings": int(row.get("excluded_listings") or 0),
    }
