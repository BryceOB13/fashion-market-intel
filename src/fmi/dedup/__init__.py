"""Deduplication and listing identity over high-volume resale intake.

Four duplicate classes, kept strictly apart because they answer different
questions and have different consequences. Conflating any two of them
corrupts a supply count or, worse, invents a sale:

| dup_class              | question                                  | decided by            |
|------------------------|-------------------------------------------|-----------------------|
| redundant_observation  | did we observe this payload before?       | content_sha256 match  |
| platform_duplicate     | is this one platform listing under two    | canonical URL, folded |
|                        | identities?                               | id, explicit repostId |
| same_garment           | are these two distinct listings the same  | similarity score,     |
|                        | item, within or across sources?           | human QA above floor  |
| relisting_chain        | did one item disappear and come back?     | timing plus text      |

fmi.dedup.exact holds the two deterministic classes, the canonical URL and
listing-key functions, the listing_duplicates flag store, the census and
the supply counter. fmi.dedup.near holds the two inferred classes: blocked
and scored same-garment candidates, and relisting chains.

Everything is a FLAG, never a deletion. Rows land in listing_duplicates
carrying group_id, dup_class, confidence, evidence_json and decided_by, so
a supply count excludes a duplicate with an anti-join while every
observation, listing and snapshot row stays exactly as captured, and a
reviewer can always see why a row was flagged. decided_by NULL means
"candidate, pending human review", and an undecided candidate is never
excluded from a count.

Two workbook rules govern this package and are enforced in the code, not
just documented:

- A duplicate, a delisting or a re-post is NEVER evidence of a sale. Asks,
  market quotes, listing supply and explicit sales stay separate facts, so
  a relisting chain refuses to link past a listing that actually sold and
  every chain carries is_sale_evidence False.
- Point-in-time: every pass is bounded at an as-of cutoff and reads only
  observations available by then, so replaying an earlier cutoff cannot see
  a later observation.
"""

from fmi.dedup.exact import (
    CONFIDENCE_EXPLICIT_REPOST,
    CONFIDENCE_REDUNDANT_OBSERVATION,
    CONFIDENCE_SAME_CANONICAL_URL,
    CONFIDENCE_SAME_LISTING_ID,
    DECIDED_BY_PLATFORM_DUPLICATE,
    DECIDED_BY_REDUNDANT_OBSERVATION,
    DEDUP_VERSION,
    DUP_CLASS_PLATFORM_DUPLICATE,
    DUP_CLASS_REDUNDANT_OBSERVATION,
    DUP_CLASS_RELISTING_CHAIN,
    DUP_CLASS_SAME_GARMENT,
    DUP_CLASSES,
    LISTING_DUPLICATES_DDL,
    REPOST_ID_JSON_PATHS,
    SUPPLY_EXCLUDED_DUP_CLASSES,
    TRACKING_QUERY_PARAM_PREFIXES,
    TRACKING_QUERY_PARAMS,
    DedupeReport,
    DuplicateRow,
    active_supply_counts,
    canonical_listing_key,
    canonicalize_url,
    dedupe_observations,
    dedupe_platform_duplicates,
    dedupe_report,
    ensure_duplicates_table,
    flag_all_duplicates,
    is_redundant_observation,
    write_duplicate_rows,
)
from fmi.dedup.near import (
    DECIDED_BY_RELISTING_CHAIN,
    DECIDED_BY_SAME_GARMENT_AUTO,
    DEFAULT_NEAR_PARAMS,
    DEFAULT_RELISTING_PARAMS,
    NEVER_MERGED_NOTE,
    NOT_A_SALE_NOTE,
    TITLE_NOISE_TOKENS,
    NearDupParams,
    NearDupPair,
    NearDupResult,
    PairScore,
    RelistingChain,
    RelistingLink,
    RelistingParams,
    blocking_key,
    find_near_duplicates,
    find_relisting_chains,
    normalize_title,
    persist_near_duplicates,
    persist_relisting_chains,
    price_proximity,
    score_pair,
    title_tokens,
    token_jaccard,
    trigram_similarity,
    trigrams,
)

__all__ = [
    "CONFIDENCE_EXPLICIT_REPOST",
    "CONFIDENCE_REDUNDANT_OBSERVATION",
    "CONFIDENCE_SAME_CANONICAL_URL",
    "CONFIDENCE_SAME_LISTING_ID",
    "DECIDED_BY_PLATFORM_DUPLICATE",
    "DECIDED_BY_REDUNDANT_OBSERVATION",
    "DECIDED_BY_RELISTING_CHAIN",
    "DECIDED_BY_SAME_GARMENT_AUTO",
    "DEDUP_VERSION",
    "DEFAULT_NEAR_PARAMS",
    "DEFAULT_RELISTING_PARAMS",
    "DUP_CLASSES",
    "DUP_CLASS_PLATFORM_DUPLICATE",
    "DUP_CLASS_REDUNDANT_OBSERVATION",
    "DUP_CLASS_RELISTING_CHAIN",
    "DUP_CLASS_SAME_GARMENT",
    "LISTING_DUPLICATES_DDL",
    "NEVER_MERGED_NOTE",
    "NOT_A_SALE_NOTE",
    "REPOST_ID_JSON_PATHS",
    "SUPPLY_EXCLUDED_DUP_CLASSES",
    "TITLE_NOISE_TOKENS",
    "TRACKING_QUERY_PARAMS",
    "TRACKING_QUERY_PARAM_PREFIXES",
    "DedupeReport",
    "DuplicateRow",
    "NearDupPair",
    "NearDupParams",
    "NearDupResult",
    "PairScore",
    "RelistingChain",
    "RelistingLink",
    "RelistingParams",
    "active_supply_counts",
    "blocking_key",
    "canonical_listing_key",
    "canonicalize_url",
    "dedupe_observations",
    "dedupe_platform_duplicates",
    "dedupe_report",
    "ensure_duplicates_table",
    "find_near_duplicates",
    "find_relisting_chains",
    "flag_all_duplicates",
    "is_redundant_observation",
    "normalize_title",
    "persist_near_duplicates",
    "persist_relisting_chains",
    "price_proximity",
    "score_pair",
    "title_tokens",
    "token_jaccard",
    "trigram_similarity",
    "trigrams",
    "write_duplicate_rows",
]
