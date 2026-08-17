"""fashion-market-intel MCP server.

Exposes three layers to any MCP-capable agent:

1. **The greats** -- attributed profiles of fashion's defining thinkers
   (designers, forecasters, theorists, critics, commercial strategists).
   Every quote is exact and carries its source; agents should present this
   material as "what X argued, per [source]", never as the person speaking.
2. **The market** -- read-only analytics over the Grailed corpus in the
   configured database (2.5M+ snapshots, 1.26M realized sales): price
   distributions, brand leaderboards, seller concentration, condition
   premiums, sold-side summaries.
3. **The language layer** -- which title terms are associated with money
   actually paid, and each term's lifecycle (emerging / spiking / holding /
   faded), computed from sold prices only.

Run locally over stdio:

    fmi-mcp                      # console script
    python -m fmi.mcp_server     # equivalent

The database is chosen exactly as everywhere else in fmi: DATABASE_URL
selects Postgres, otherwise the local DuckDB file. Every tool is read-only.
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from decimal import Decimal
from typing import Any

from fastmcp import FastMCP

from fmi.config import settings
from fmi.vision import GreatsRegistry

_INSTRUCTIONS = (
    "Read-only fashion-market intelligence over the Grailed resale corpus, "
    "plus an attributed reference library of fashion's great thinkers. "
    "Profile content is documented public thinking with exact, sourced "
    "quotes -- present it as attributed material ('as Abloh argued at "
    "Harvard GSD, ...'), never as the person speaking now. Market numbers "
    "are computed from stored snapshots; sold-side figures come from "
    "realized sale prices, ask-side figures from listing asks, and the two "
    "are never conflated."
)

mcp = FastMCP(name="fashion-market-intel", instructions=_INSTRUCTIONS)

_registry: GreatsRegistry | None = None


def _greats() -> GreatsRegistry:
    global _registry
    if _registry is None:
        _registry = GreatsRegistry.load()
    return _registry


def _connect() -> Any:
    from fmi.db.connection import connect

    return connect(settings.duckdb_path, apply_schema=False)


def _plain(value: Any) -> Any:
    """JSON-safe: Decimals to float, dataclasses to dicts, recursively."""
    if isinstance(value, Decimal):
        return float(value)
    if is_dataclass(value) and not isinstance(value, type):
        return _plain(asdict(value))
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


# --------------------------------------------------------------------------
# The greats
# --------------------------------------------------------------------------

def list_greats() -> list[dict[str, Any]]:
    """Every profile in the library: name, era, roles, tags, frameworks."""
    return [great.summary() for great in _greats().all()]


def consult_great(name: str) -> dict[str, Any]:
    """One full profile: philosophy, frameworks, exact sourced quotes,
    when to consult this lens, and what in the resale market embodies it."""
    great = _greats().get(name)
    if great is None:
        known = ", ".join(sorted(g.name for g in _greats().all()))
        return {"error": f"no profile matches {name!r}", "available": known}
    return great.as_dict()


def find_greats(niche: str, limit: int = 3) -> list[dict[str, Any]]:
    """Match a niche or problem statement ('naming a streetwear collab',
    'luxury pricing strategy') to the most relevant voices, ranked."""
    return [
        {"match_score": score, **great.as_dict()}
        for score, great in _greats().find(niche, limit=limit)
    ]


# --------------------------------------------------------------------------
# The market
# --------------------------------------------------------------------------

def market_price_distribution(
    brand: str | None = None, category: str | None = None, currency: str = "USD"
) -> dict[str, Any]:
    """Ask-price quantiles over latest ACTIVE listings in one currency."""
    from fmi.analytics.market_metrics import price_distribution
    from fmi.normalize.currency import validate_currency

    currency = validate_currency(currency)
    conn = _connect()
    try:
        return _plain(price_distribution(
            conn, brand=brand, category=category, currency=currency
        ))
    finally:
        conn.close()


def market_brand_leaderboard(
    limit: int = 20, currency: str = "USD"
) -> list[dict[str, Any]]:
    """Brands ranked by live supply and asks within one currency."""
    from fmi.analytics.market_metrics import brand_leaderboard
    from fmi.normalize.currency import validate_currency

    currency = validate_currency(currency)
    conn = _connect()
    try:
        return _plain(brand_leaderboard(conn, limit=limit, currency=currency))
    finally:
        conn.close()


def market_seller_concentration(brand: str | None = None) -> dict[str, Any]:
    """Gini and top-seller shares of active supply; finds bulk operations."""
    from fmi.analytics.market_metrics import seller_concentration

    conn = _connect()
    try:
        return _plain(seller_concentration(conn, brand=brand))
    finally:
        conn.close()


def market_condition_premium(
    brand: str, currency: str = "USD"
) -> list[dict[str, Any]]:
    """Median ask per condition against the same-currency brand median."""
    from fmi.analytics.market_metrics import condition_premium
    from fmi.normalize.currency import validate_currency

    currency = validate_currency(currency)
    conn = _connect()
    try:
        return _plain(condition_premium(conn, brand, currency=currency))
    finally:
        conn.close()


def market_sold_summary(brand: str, currency: str = "USD") -> dict[str, Any]:
    """Realized-sale summary for a brand: volume and median SOLD price per
    year. Sold prices are transactions, not asks. Nominal prices are filtered
    to one explicit ISO 4217 currency and are never blended."""
    from fmi.normalize.currency import validate_currency

    currency = validate_currency(currency)
    conn = _connect()
    try:
        rows = conn.execute(
            """
            SELECT CAST(EXTRACT(YEAR FROM s.observed_at) AS INTEGER) AS sold_year,
                   count(*) AS n,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY s.sold_price) AS median_sold
            FROM listing_snapshots AS s
            JOIN resale_listings AS l
              ON lower(l.source) = lower(s.source)
             AND l.listing_id = s.listing_id
            WHERE lower(s.source) = 'grailed' AND s.status = 'sold'
              AND s.sold_price > 0
              AND upper(s.currency) = ?
              AND lower(COALESCE(l.brand, l.brand_raw)) = lower(?)
            GROUP BY sold_year ORDER BY sold_year
            """,
            [currency, brand],
        ).fetchall()
    finally:
        conn.close()
    return {
        "brand": brand,
        "currency": currency,
        "by_year": [
            {"year": int(year), "n_sold": int(n), "median_sold": float(med)}
            for year, n, med in rows
        ],
        "total_sold": sum(int(n) for _, n, _ in rows),
    }


# --------------------------------------------------------------------------
# The language layer
# --------------------------------------------------------------------------

def language_term_value(
    brand: str | None = None,
    category: str | None = None,
    min_n: int = 25,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Title terms ranked by realized median price within a scope, each
    labeled emerging / spiking / holding / faded. Scope by brand and/or
    category -- premiums only mean something against comparable goods."""
    from fmi.analytics.language import term_value

    conn = _connect()
    try:
        return _plain(
            term_value(conn, brand=brand, category=category, min_n=min_n, limit=limit)
        )
    finally:
        conn.close()


def language_term_trajectory(term: str, brand: str | None = None) -> list[dict[str, Any]]:
    """One term's yearly sold volume and median realized price."""
    from fmi.analytics.language import term_trajectory

    conn = _connect()
    try:
        return _plain(term_trajectory(conn, term, brand=brand))
    finally:
        conn.close()


# --------------------------------------------------------------------------
# The discourse layer (Reddit) -- the OPINION tier
#
# Epistemic hierarchy, per the operator: Grailed realized sales are the
# source of truth (money actually paid); Reddit is the record of people's
# opinions (what communities discuss and how the talk moves). Transactions
# outrank discourse; both outrank taste. Tools below read the
# streetwear-trend-detector corpus: 67M comments, 6M+ submissions,
# 2013 through early 2026, plus its curated entity lexicon and per-entity
# lifecycle stages.
# --------------------------------------------------------------------------

def _trends_db_path() -> Any:
    """Where the discourse rollup lives: FMI_TRENDS_DB, else
    `<detector runtime dir>/trends.duckdb` (see fmi.config)."""
    return settings.trends_db_path


def _trends_db() -> Any:
    import duckdb

    path = _trends_db_path()
    if not path.is_file():
        raise FileNotFoundError(
            f"trends database not found at {path}. Build it with the "
            "streetwear-trend-detector package, or set FMI_TRENDS_DB to "
            "the path of an existing trends.duckdb."
        )
    return duckdb.connect(str(path), read_only=True)


def reddit_term_trajectory(term: str, since_year: int = 2020) -> dict[str, Any]:
    """Yearly mention counts for a term across 67M fashion-community Reddit
    comments (FashionReps, Sneakers, streetwear, malefashionadvice,
    streetwearstartup, Depop, ...). This is DISCOURSE -- opinion, not
    transactions; pair it with language_term_value for the money side."""
    wanted = term.strip().lower()
    if not wanted:
        return {"error": "empty term"}
    conn = _trends_db()
    try:
        rows = conn.execute(
            """
            SELECT CAST(EXTRACT(year FROM created_at) AS INTEGER) AS yr,
                   count(*) AS n,
                   count(DISTINCT subreddit) AS subreddits
            FROM comments
            WHERE txt LIKE '%' || ? || '%' AND EXTRACT(year FROM created_at) >= ?
            GROUP BY 1 ORDER BY 1
            """,
            [wanted, int(since_year)],
        ).fetchall()
    finally:
        conn.close()
    return {
        "term": wanted,
        "tier": "discourse (opinion) -- transactions outrank this",
        "by_year": [
            {"year": int(y), "mentions": int(n), "subreddits": int(s)}
            for y, n, s in rows
        ],
    }


def reddit_entity_stage(entity: str) -> dict[str, Any]:
    """Lifecycle stage for a tracked fashion entity (technique, silhouette,
    aesthetic, blank, brand-benchmark...): stage, z-score, acceleration,
    breakout month. Discourse tier -- what communities are saying, not what
    buyers are paying."""
    wanted = entity.strip().lower()
    conn = _trends_db()
    try:
        rows = conn.execute(
            """
            SELECT entity, stage, CAST(mo AS VARCHAR), n, z, accel, n_subs
            FROM lifecycle
            WHERE lower(entity) = ?
            ORDER BY mo DESC LIMIT 6
            """,
            [wanted],
        ).fetchall()
        breakout = conn.execute(
            "SELECT CAST(breakout_mo AS VARCHAR) FROM breakouts WHERE lower(entity) = ?",
            [wanted],
        ).fetchone()
        if not rows:
            known = [
                r[0]
                for r in conn.execute(
                    "SELECT entity FROM lexicon ORDER BY entity"
                ).fetchall()
            ]
            return {"error": f"entity {entity!r} not tracked", "tracked_entities": known}
    finally:
        conn.close()
    return {
        "entity": wanted,
        "tier": "discourse (opinion) -- transactions outrank this",
        "breakout_month": breakout[0] if breakout else None,
        "recent_months": [
            {
                "month": mo,
                "stage": stage,
                "mentions": int(n),
                "z": float(z) if z is not None else None,
                "accel": float(a) if a is not None else None,
                "subreddits": int(ns) if ns is not None else None,
            }
            for _, stage, mo, n, z, a, ns in rows
        ],
    }


# --------------------------------------------------------------------------
# NOTE: this server is purely informational -- the greats, the market,
# the language layer, the discourse layer -- and read-only. The original
# per-question helpers above stay importable as a library.
# ======================================================================
#     THE CONSOLIDATED SURFACE — docs/TOOL_SURFACE_AUDIT.md, market side
#
# Twelve tools collapse to four. The originals stay importable; the
# registration below is what an agent sees. Every selector is a closed
# enum and an invalid value returns the valid set.
# ======================================================================

_PRICE_VIEWS = ("distribution", "leaderboard", "concentration",
                "condition", "sold")


def market_prices(view: str, currency: str, brand: str = "",
                  category: str = "", limit: int = 20) -> Any:
    """Market price facts from the Grailed corpus, in ONE currency.

    `currency` is REQUIRED (ISO 4217, e.g. "USD") because nominal prices
    in mixed currencies are meaningless -- blending them silently corrupts
    every median downstream, and a required parameter prevents it.

    Views (closed set -- an invalid view returns this list):

      distribution   ask-price quantiles over latest ACTIVE listings.
                     Optional `brand`, `category`.
      leaderboard    brands ranked by live supply; median ask,
                     dispersion, sellers. `limit` rows.
      concentration  seller concentration. Optional `brand`.
                     (`currency` accepted and unused: counts, not
                     prices.)
      condition      median ask per condition vs the brand median.
                     `brand` required.
      sold           REALIZED sales by year for `brand` -- transactions,
                     not asks. `brand` required.

    Asks are hope; sold is truth. Never mix the two in one argument.
    """
    if view not in _PRICE_VIEWS:
        return {"error": f"unknown view {view!r}",
                "valid_views": list(_PRICE_VIEWS)}
    if view == "distribution":
        return market_price_distribution(brand=brand or None,
                                         category=category or None,
                                         currency=currency)
    if view == "leaderboard":
        return market_brand_leaderboard(limit=limit, currency=currency)
    if view == "concentration":
        return market_seller_concentration(brand=brand or None)
    if view == "condition":
        if not brand:
            return {"error": "view 'condition' requires `brand`"}
        return market_condition_premium(brand, currency=currency)
    if not brand:
        return {"error": "view 'sold' requires `brand`"}
    return market_sold_summary(brand, currency=currency)


_LANGUAGE_VIEWS = ("value", "trajectory")


def market_language(view: str, term: str = "", brand: str = "",
                    category: str = "", min_n: int = 25,
                    limit: int = 30) -> Any:
    """What garment-title language is worth in REALIZED sales.

    Views (closed set):

      value       terms ranked by realized median within a scope
                  (`brand` and/or `category`); each labeled emerging /
                  spiking / holding / faded. A premium only means
                  something against comparable goods, so scope it.
      trajectory  one `term`'s realized volume and median by year.
                  `term` required.

    Sold prices only -- this tool never reads asks.
    """
    if view not in _LANGUAGE_VIEWS:
        return {"error": f"unknown view {view!r}",
                "valid_views": list(_LANGUAGE_VIEWS)}
    if view == "value":
        return language_term_value(brand=brand or None,
                                   category=category or None,
                                   min_n=min_n, limit=limit)
    if not term:
        return {"error": "view 'trajectory' requires `term`"}
    return language_term_trajectory(term, brand=brand or None)


_DISCOURSE_VIEWS = ("term", "entity")


def market_discourse(view: str, name: str, since_year: int = 2020,
                     scan_raw: bool = False) -> Any:
    """What communities are SAYING -- the opinion tier, never the truth
    tier. Reddit discourse, kept deliberately separate from prices.

    Views (closed set):

      term     yearly mention trajectory. Served from the precomputed
               per-entity rollup when `name` matches a tracked entity --
               milliseconds. For an UNTRACKED term this returns the
               tracked list instead of scanning, because the scan is a
               leading-wildcard match over 67M raw comments and takes
               MINUTES. Pass `scan_raw=True` to force it, knowingly.
      entity   lifecycle stage for a tracked entity: stage, z-score,
               acceleration, breakout month.

    Measured 2026-08-06: the rollup path is ~15ms, the raw scan 145,000ms.
    An agent must never trigger the second by accident.
    """
    if view not in _DISCOURSE_VIEWS:
        return {"error": f"unknown view {view!r}",
                "valid_views": list(_DISCOURSE_VIEWS)}
    if view == "entity":
        return reddit_entity_stage(name)

    wanted = name.strip().lower()
    if not wanted:
        return {"error": "empty term"}

    conn = _trends_db()
    try:
        tracked = [r[0] for r in conn.execute(
            "SELECT entity FROM lexicon ORDER BY entity").fetchall()]
        match = next((e for e in tracked if e.lower() == wanted), None)
        if match is None:
            match = next((e for e in tracked if wanted in e.lower()), None)
        if match is not None:
            rows = conn.execute(
                """
                SELECT CAST(EXTRACT(year FROM mo) AS INTEGER) AS yr,
                       sum(n) AS n, max(n_subs) AS subs
                FROM mentions_comments
                WHERE lower(entity) = ? AND EXTRACT(year FROM mo) >= ?
                GROUP BY 1 ORDER BY 1
                """,
                [match.lower(), int(since_year)],
            ).fetchall()
            return {
                "term": match,
                "matched_from": wanted,
                "source": "precomputed rollup (mentions_comments)",
                "tier": "discourse (opinion) -- transactions outrank this",
                "by_year": [{"year": int(y), "mentions": int(n),
                             "subreddits": int(s) if s is not None else None}
                            for y, n, s in rows],
            }
    finally:
        conn.close()

    if not scan_raw:
        return {
            "error": f"{name!r} is not a tracked entity",
            "why": "the only way to answer an untracked term is a "
                   "leading-wildcard scan of 67M raw comments, measured at "
                   "~145 seconds. Refused by default.",
            "options": ["pick a tracked entity from `tracked_entities`",
                        "call again with scan_raw=True to accept the cost"],
            "tracked_entities": tracked,
        }
    return reddit_term_trajectory(name, since_year=since_year)


_GREATS_MODES = ("list", "find", "consult")


def greats(mode: str, query: str = "", limit: int = 3) -> Any:
    """The reference library of fashion's documented thinkers.

    Modes (closed set):

      list      every profile: name, era, roles, tags.
      find      match a niche or problem ("luxury pricing strategy") to
                the most relevant voices; `query` required.
      consult   one full profile with exact sourced quotes; `query` is
                the name.

    Profiles are documented public thinking with sourced quotes --
    present them as attributed material, never as the person speaking.
    """
    if mode not in _GREATS_MODES:
        return {"error": f"unknown mode {mode!r}",
                "valid_modes": list(_GREATS_MODES)}
    if mode == "list":
        # AN INDEX, NOT A LIBRARY. The full summary is ~870 bytes each
        # and 33KB across 37 profiles -- about 8k tokens to answer "who
        # is in here". Prose `era` and full `roles` sentences belong in
        # the profile; the index carries the name, the decade span and
        # the tags you would actually filter on. `consult` opens one.
        out = []
        for g in list_greats():
            era = str(g.get("era", ""))
            out.append({
                "name": g["name"],
                # first year-range token: "1992-2010", not the paragraph
                "era": era.split("(")[0].strip()[:24],
                "niche_tags": g.get("niche_tags", [])[:6],
            })
        return out
    if mode == "find":
        if not query:
            return {"error": "mode 'find' requires `query`"}
        # SUMMARIES, not full profiles. `find_greats` returns as_dict()
        # per hit -- 8.4KB each, 37KB for three results, ~9k tokens of
        # an agent's context to answer "who should I read". The full
        # profile is one `consult` call away and is what that mode is
        # for.
        return [{"match_score": row["match_score"],
                 **{k: row[k] for k in ("name", "era", "roles",
                                        "niche_tags") if k in row},
                 "consult_for_full_profile": row["name"]}
                for row in find_greats(query, limit=limit)]
    if not query:
        return {"error": "mode 'consult' requires `query` (the name)"}
    return consult_great(query)


for _fn in (
    # docs/TOOL_SURFACE_AUDIT.md: twelve tools consolidated to four.
    # The originals remain importable; only registration changed.
    market_prices,
    market_language,
    market_discourse,
    greats,
):
    mcp.tool(_fn)


def _verify_trends_source() -> None:
    """Fail at startup, not at query time, when the corpus is unreadable.

    The trends database's comments/submissions tables are VIEWS over
    read_parquet() with absolute paths into streetwear-trend-detector/.
    Move or rename that directory and the server still starts and still
    registers every tool -- then returns a confusing error (or nothing)
    on the first discourse query, typically inside someone else's session.
    A one-month probe at startup converts that into an immediate, plain
    failure naming the actual problem.
    """
    conn = None
    try:
        # connect() itself throws on a missing/moved .duckdb file, so it
        # belongs inside the probe, not before it.
        conn = _trends_db()
        conn.execute(
            "SELECT count(*) FROM comments WHERE mo = '2024-01-01'"
        ).fetchone()
    except Exception as exc:
        raise SystemExit(
            "fmi-mcp: trends corpus is not readable. The comments view "
            "reads parquet from an absolute path under "
            "streetwear-trend-detector/data/subset/ -- if that directory "
            f"moved, the views must be re-created. Underlying error: {exc}"
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def main() -> None:
    # Resolve DATABASE_URL and friends from Prefect Secret blocks when the
    # opt-in flag is armed (FMI_LOAD_RUNTIME_SECRETS=1), so the MCP config
    # never stores a DSN in plaintext. Without the flag, or without Prefect
    # installed, the server falls back to the local DuckDB file.
    try:
        from fmi.orchestration.prefect_flows import load_runtime_secrets

        load_runtime_secrets()
    except Exception:
        pass
    _verify_trends_source()
    mcp.run()


if __name__ == "__main__":
    main()
