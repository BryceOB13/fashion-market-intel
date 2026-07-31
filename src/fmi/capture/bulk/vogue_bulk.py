"""Vogue Runway collection harvest at season breadth (Cultural evidence family).

This is the archive-and-resurgence side of the corpus. Market data says
what a garment costs today; a contemporaneous collection review says what
the garment was understood to MEAN when it was shown, in the language
used at the time. Source Overview rates Vogue Runway "very high for
collection terminology, reception and influences", and the season index
pattern is the same hub pattern as fmi.capture.adapters.grailed_grid: one
season index page names every house that showed that season, so one
fetched document yields the whole discovery list for a cohort.

WHAT THIS MODULE ACTUALLY DOES ON vogue.com TODAY
-------------------------------------------------
Two halves. The parsing half (parse_collection_review and the adapter
below) operates on HTML the project already holds lawfully by another
route: a human's own browser session handed over through
fmi.capture.hitl, or a licensed evidence copy. Parsing bytes already
held is not a fetch. The fetching half, CollectionHarvester, is a
rate-limited plain-HTTP client with no identity changes; it stops on a
403 or 429. It has NO robots.txt check of its own: confirming that a
host's robots directives and terms permit the plain season and
collection paths is the operator's job before pointing it at a live
site. No script or flow in this repository runs it against vogue.com.

COPYRIGHT POSTURE
-----------------
A Vogue review is a copyrighted critical work. The Source Mappings row
for evidence_text says to store a licensed or local evidence copy and to
surface only short snippets. This module never stores a full review body
anywhere: not in description, not in raw_json, not in a look list. Every
text field passes through truncate_excerpt() against
EVIDENCE_EXCERPT_MAX_CHARS, and the row carries
evidence_full_text_stored=False so a downstream consumer can assert it.
The durable evidence is the pairing the workbook actually needs: a short
excerpt, the source URL, and the publication date.

EXTRACTION ROUTES
-----------------
fmi.capture.adapters.vogue_runway.VogueRunwayAdapter reads build-hashed
CSS class names ("collection-house", "review-text"). Those selectors were
never calibrated against a live Vogue page, and they cannot be,
because calibrating would require fetching a page robots
forbids. They are therefore treated as the LAST resort here. The
preference order is JSON-LD, then publisher meta tags (og: and
article:), then a <time datetime> element, then the parent's class
selectors, then the URL slug. Whichever route supplied each field is
recorded in raw_json.extraction_routes, so a later calibration can tell
which fields were guessed and which came from stable metadata.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import unescape
from typing import Any, Callable, Iterable, Iterator, Sequence
from urllib.parse import urlsplit

from fmi.capture.adapters.base import (
    ParsedObservation,
    extract_json_ld,
    parse_date_text,
    set_extras,
    visible_text,
)
from fmi.capture.adapters.vogue_runway import SEASON_TYPE_BY_WORD, VogueRunwayAdapter
from fmi.capture.rate_limit import DomainRateLimiter, StopRoute
from fmi.vocab.controlled_values import (
    DocumentType,
    ResultStatus,
    SeasonType,
    TemporalRole,
    TimestampPrecision,
)

__all__ = [
    "BULK_PARSER_VERSION",
    "CollectionHarvester",
    "CollectionResult",
    "EVIDENCE_EXCERPT_MAX_CHARS",
    "FASHION_SHOWS_BASE",
    "LOOK_TEXT_MAX_CHARS",
    "SeasonResult",
    "VOGUE_BASE",
    "VogueCollectionAdapter",
    "discover_collection_urls",
    "parse_collection_page",
    "season_index_urls",
    "truncate_excerpt",
]

# Versioned parser constant (Collection Standard step 17, change control).
BULK_PARSER_VERSION = "2026.07.1"

VOGUE_BASE = "https://www.vogue.com"
FASHION_SHOWS_BASE = "https://www.vogue.com/fashion-shows"

# Conservative rate limit for polite requests
DEFAULT_DELAY_SECONDS = 5.0

_FETCH_TIMEOUT_SECONDS = 30.0

EVIDENCE_EXCERPT_MAX_CHARS = 400
"""Hard ceiling, in characters, on any stored fragment of a Vogue review.

A collection review is a copyrighted critical work, and the Source
Mappings row for Vogue's evidence_text field is explicit: store a
licensed or local evidence copy and surface only short snippets. Four
hundred characters is roughly two sentences. It is enough to preserve the
reviewer's actual language for term extraction and for a citation a human
can verify against the source URL, and far too little to substitute for
reading the review, which is the line that matters.

The limit is enforced in one place, truncate_excerpt(), and every text
field on the row goes through it. Nothing in this module writes an
untruncated review body to any column, including raw_json. Raising this
number is a licensing decision, not a tuning decision.
"""

LOOK_TEXT_MAX_CHARS = 200
"""Ceiling on each numbered look caption, for the same reason as above.

Look captions are short by nature, so this rarely bites; it exists so
that a page whose markup puts prose inside a look element cannot smuggle
the review body in through the look list.
"""

_EXCERPT_ELLIPSIS = "..."




# ---------------------------------------------------------------------------
# URL construction and hub discovery
# ---------------------------------------------------------------------------

# A season slug always carries a four-digit year ("fall-2004-ready-to-wear",
# "resort-2025", "spring-2026-menswear"). Requiring the year is what keeps
# navigation paths such as /fashion-shows/designer/<slug> out of the
# collection list without needing an allowlist of every non-season segment.
_RX_SEASON_YEAR = re.compile(r"(?:19|20)\d{2}")

# Two-segment paths under /fashion-shows that are navigation, not a
# collection. The year test above already excludes most of them; this set
# catches the ones that could contain a year by accident.
_NON_SEASON_SEGMENTS = frozenset(
    {
        "designer",
        "designers",
        "city",
        "cities",
        "season",
        "seasons",
        "street-style",
        "latest-shows",
        "video",
        "videos",
        "tag",
        "tags",
        "live",
        "collection",
        "slideshow",
    }
)

_RX_HREF = re.compile(r'href\s*=\s*"([^"]+)"', re.IGNORECASE)
_RX_COLLECTION_PATH = re.compile(r"^/fashion-shows/([^/?#]+)/([^/?#]+)/?$")


def _clean_slug(value: str) -> str:
    """Normalize one URL path segment supplied by a caller.

    Rejects anything carrying a query or fragment: vogue.com's wildcard
    robots group disallows /*? outright, and a collection index is a plain
    path, so a caller passing a query string is a bug worth surfacing
    rather than a URL worth building.
    """
    slug = " ".join(str(value or "").split()).strip("/").lower()
    if not slug:
        raise ValueError("season slug is empty")
    if any(ch in slug for ch in "?#"):
        raise ValueError(
            f"season slug {value!r} carries a query or fragment; collection index "
            "paths are plain paths (vogue.com robots disallows /*? for the "
            "wildcard group)"
        )
    return slug.replace(" ", "-")


def season_index_urls(
    seasons: Iterable[str],
    base: str = FASHION_SHOWS_BASE,
) -> list[dict[str, str]]:
    """Build one collection-index URL per season slug.

    seasons are Vogue season slugs such as "fall-2004-ready-to-wear" or
    "resort-2025". Returns dicts of {url, url_kind, entity_hint,
    season_slug} in the shape fmi.capture.queue.FetchQueue.enqueue_many
    consumes, deduplicated with input order preserved.

    A season index is the hub in the hub-grid sense: one fetched document
    names every house that showed that season, which is the whole
    discovery list for the cohort. Coverage therefore comes from breadth
    across many season slugs, exactly as
    fmi.capture.adapters.grailed_grid.hub_urls gets coverage from many
    narrow hub URLs rather than from paginating one broad page.
    """
    root = base.rstrip("/")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in seasons:
        slug = _clean_slug(raw)
        if slug in seen:
            continue
        seen.add(slug)
        out.append(
            {
                "url": f"{root}/{slug}",
                "url_kind": "hub",
                "entity_hint": slug,
                "season_slug": slug,
            }
        )
    return out


def _iter_json_ld_urls(html: str) -> Iterator[str]:
    """Yield every string that looks like a URL from the page's JSON-LD.

    Season index pages commonly carry an ItemList of the collections they
    link to. Reading it costs one JSON parse and survives a CSS change,
    so it runs alongside the href scan rather than instead of it.
    """

    def walk(node: Any) -> Iterator[str]:
        if isinstance(node, str):
            if "/fashion-shows/" in node:
                yield node
        elif isinstance(node, dict):
            for value in node.values():
                yield from walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from walk(value)

    for doc in extract_json_ld(html):
        yield from walk(doc)


def discover_collection_urls(
    html: str,
    base_url: str = VOGUE_BASE,
) -> list[dict[str, str]]:
    """Read /fashion-shows/<season>/<house> links off a rendered index page.

    Mirrors the discovery half of the hub-grid pattern: the hub page is
    parsed for the individual documents it points at, and each returned
    dict is ready for the fetch queue. Deep paths such as
    .../<house>/slideshow/collection are excluded, because the review page
    is the collection grain; navigation paths such as
    /fashion-shows/designer/<slug> are excluded by requiring a year in the
    season segment.

    Returns dicts of {url, url_kind, entity_hint, season_slug,
    house_slug, collection_id_candidate}, deduplicated on URL with first
    appearance order preserved. collection_id_candidate matches the
    identifier VogueRunwayAdapter derives from a collection URL, so
    discovery and parsing agree on the collection key without a join.
    """
    root = base_url.rstrip("/")
    hostname = (urlsplit(root).hostname or "").lower()
    candidates: list[str] = [m.group(1) for m in _RX_HREF.finditer(html)]
    candidates.extend(_iter_json_ld_urls(html))

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for candidate in candidates:
        href = unescape(candidate.strip())
        if not href:
            continue
        parts = urlsplit(href)
        if parts.scheme and parts.scheme not in ("http", "https"):
            continue
        if parts.hostname and (parts.hostname or "").lower() != hostname:
            # Off-site link, or a Vogue sister site; not this origin's
            # collection page.
            continue
        path = parts.path
        if not path.startswith("/"):
            continue
        match = _RX_COLLECTION_PATH.match(path)
        if not match:
            continue
        season_slug, house_slug = match.group(1).lower(), match.group(2).lower()
        if season_slug in _NON_SEASON_SEGMENTS or house_slug in _NON_SEASON_SEGMENTS:
            continue
        if not _RX_SEASON_YEAR.search(season_slug):
            continue
        url = f"{root}/fashion-shows/{season_slug}/{house_slug}"
        if url in seen:
            continue
        seen.add(url)
        out.append(
            {
                "url": url,
                "url_kind": "document",
                "entity_hint": house_slug,
                "season_slug": season_slug,
                "house_slug": house_slug,
                "collection_id_candidate": f"{house_slug}:{season_slug}",
            }
        )
    return out


# ---------------------------------------------------------------------------
# excerpt handling
# ---------------------------------------------------------------------------


def truncate_excerpt(
    text: str | None,
    limit: int = EVIDENCE_EXCERPT_MAX_CHARS,
) -> tuple[str | None, bool]:
    """Collapse whitespace and cut text to at most limit characters.

    Returns (excerpt, truncated). The returned string, including the
    trailing ellipsis marker, never exceeds limit, so the documented
    ceiling is the real ceiling rather than a ceiling plus three. Cuts
    prefer the last word boundary in the window, but only when that
    boundary is reasonably deep into it, so a single long token cannot
    collapse the excerpt to nothing.

    This is the single enforcement point for EVIDENCE_EXCERPT_MAX_CHARS.
    Every text fragment this module stores passes through it.
    """
    if text is None:
        return (None, False)
    collapsed = re.sub(r"\s+", " ", unescape(str(text))).strip()
    if not collapsed:
        return (None, False)
    if limit <= 0:
        return (None, True)
    if len(collapsed) <= limit:
        return (collapsed, False)
    keep = max(1, limit - len(_EXCERPT_ELLIPSIS))
    window = collapsed[:keep]
    cut = window.rfind(" ")
    if cut >= int(keep * 0.6):
        window = window[:cut]
    return (window.rstrip(" ,;:.") + _EXCERPT_ELLIPSIS, True)


# ---------------------------------------------------------------------------
# metadata extraction
# ---------------------------------------------------------------------------

_RX_META_TAG = re.compile(r"<meta\b([^>]*?)/?>", re.IGNORECASE)
_RX_ATTR = re.compile(r'([a-zA-Z][\w:.-]*)\s*=\s*"([^"]*)"')
_RX_TIME_ELEMENT = re.compile(
    r"<time[^>]*\bdatetime\s*=\s*\"([^\"]+)\"[^>]*>(.*?)</time>", re.S | re.IGNORECASE
)

_ARTICLE_JSON_LD_TYPES = frozenset(
    {
        "article",
        "newsarticle",
        "reportagenewsarticle",
        "review",
        "blogposting",
        "creativework",
    }
)

_PUBLISHED_META_KEYS: tuple[str, ...] = (
    "article:published_time",
    "articlepublishedtime",
    "parsely-pub-date",
    "cxenseparse:recs:publishtime",
    "datepublished",
    "date",
    "pubdate",
)
_AUTHOR_META_KEYS: tuple[str, ...] = (
    "article:author",
    "parsely-author",
    "author",
    "twitter:data1",
)
_TITLE_META_KEYS: tuple[str, ...] = ("og:title", "twitter:title", "parsely-title")
_DESCRIPTION_META_KEYS: tuple[str, ...] = (
    "og:description",
    "description",
    "twitter:description",
)


def _meta_tags(html: str) -> dict[str, str]:
    """Map every meta tag's name or property to its content, lowercased keys.

    Publisher meta tags (og:*, article:*, parsely-*) are the most stable
    machine-readable surface on an editorial page after JSON-LD: they exist
    because the publisher wants them read by other programs, and they
    survive front-end rewrites that invalidate CSS class names.
    """
    out: dict[str, str] = {}
    for tag in _RX_META_TAG.finditer(html):
        attrs = {k.lower(): v for k, v in _RX_ATTR.findall(tag.group(1))}
        key = attrs.get("property") or attrs.get("name") or attrs.get("itemprop")
        content = attrs.get("content")
        if not key or content is None:
            continue
        key = key.strip().lower()
        if key not in out:
            out[key] = unescape(content).strip()
    return out


def _first_meta(meta: dict[str, str], keys: Sequence[str]) -> str | None:
    for key in keys:
        value = meta.get(key)
        if value:
            return value
    return None


def _article_json_ld(html: str) -> dict[str, Any] | None:
    """First JSON-LD document whose @type is an article-like type."""
    for doc in extract_json_ld(html):
        if not isinstance(doc, dict):
            continue
        raw_type = doc.get("@type")
        types = raw_type if isinstance(raw_type, list) else [raw_type]
        for value in types:
            if isinstance(value, str) and value.strip().lower() in _ARTICLE_JSON_LD_TYPES:
                return doc
        graph = doc.get("@graph")
        if isinstance(graph, list):
            for node in graph:
                if not isinstance(node, dict):
                    continue
                node_type = node.get("@type")
                node_types = node_type if isinstance(node_type, list) else [node_type]
                if any(
                    isinstance(v, str) and v.strip().lower() in _ARTICLE_JSON_LD_TYPES
                    for v in node_types
                ):
                    return node
    return None


def _json_ld_name(value: Any) -> str | None:
    """Pull a display name out of a JSON-LD person/org value of any shape."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        name = value.get("name")
        return name.strip() if isinstance(name, str) and name.strip() else None
    if isinstance(value, list):
        names = [n for n in (_json_ld_name(v) for v in value) if n]
        return ", ".join(names) if names else None
    return None


def _parse_timestamp(raw: str | None) -> tuple[str | None, str | None]:
    """Parse a publication timestamp into (ISO string, precision).

    Precision is never invented: a date-only source string yields DATE
    precision, a full timestamp yields EXACT, and text that parses only
    fuzzily yields DATE because that is all it supports. Unparseable text
    yields (None, None) so the caller can flag it rather than store a
    guess.
    """
    if raw is None:
        return (None, None)
    text = str(raw).strip()
    if not text:
        return (None, None)
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        iso_date = parse_date_text(text)
        if iso_date is None:
            return (None, None)
        return (iso_date, TimestampPrecision.DATE.value)
    if len(text) <= 10:
        return (parsed.date().isoformat(), TimestampPrecision.DATE.value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (parsed.astimezone(timezone.utc).isoformat(), TimestampPrecision.EXACT.value)


# Season type resolution, ordered so that a qualifier wins over the base
# season word: "Fall 2004 Couture" is couture, not fall_winter, and
# "Spring 2015 Menswear" is menswear. The parent adapter's
# SEASON_TYPE_BY_WORD scan is dict-ordered and would answer fall_winter
# for "Pre-Fall 2020", because "FALL" is a substring of "PRE-FALL"; this
# ordering fixes that without changing the parent's controlled values.
_SEASON_TYPE_ORDER: tuple[tuple[str, str], ...] = (
    ("PRE-FALL", SEASON_TYPE_BY_WORD["PRE-FALL"]),
    ("PRE FALL", SEASON_TYPE_BY_WORD["PRE-FALL"]),
    ("COUTURE", SEASON_TYPE_BY_WORD["COUTURE"]),
    ("MENSWEAR", SEASON_TYPE_BY_WORD["MENSWEAR"]),
    ("RESORT", SEASON_TYPE_BY_WORD["RESORT"]),
    ("CRUISE", SeasonType.RESORT.value),
    ("SPRING", SEASON_TYPE_BY_WORD["SPRING"]),
    ("SUMMER", SEASON_TYPE_BY_WORD["SPRING"]),
    ("AUTUMN", SEASON_TYPE_BY_WORD["AUTUMN"]),
    ("FALL", SEASON_TYPE_BY_WORD["FALL"]),
    ("WINTER", SEASON_TYPE_BY_WORD["WINTER"]),
)

_RX_SEASON_PHRASE = re.compile(
    r"(?:Pre[-\s]Fall|Spring|Summer|Fall|Autumn|Winter|Resort|Cruise)\s+(?:19|20)\d{2}"
    r"(?:\s+(?:Ready[-\s]to[-\s]Wear|Haute\s+Couture|Couture|Menswear|Bridal))?",
    re.IGNORECASE,
)

# Multi-word slug fragments whose display form is not plain word-by-word
# title case. Substituted before the generic capitalization pass.
_SLUG_FIXUPS: tuple[tuple[str, str], ...] = (
    ("ready-to-wear", "Ready-to-Wear"),
    ("haute-couture", "Haute Couture"),
    ("pre-fall", "Pre-Fall"),
)


def _deslugify(slug: str) -> str:
    """Turn a URL slug into readable text, for use only as a last resort.

    The result is a reconstruction of a label, not the page's own wording,
    so callers record the url_slug route and raise a QA flag whenever they
    fall back to it.
    """
    text = slug.strip("/").lower()
    for index, (pattern, _display) in enumerate(_SLUG_FIXUPS):
        text = text.replace(pattern, f"@{index}@")
    words = [w for w in re.split(r"[-_\s]+", text) if w]
    rendered: list[str] = []
    for word in words:
        fixup = re.fullmatch(r"@(\d+)@", word)
        if fixup:
            rendered.append(_SLUG_FIXUPS[int(fixup.group(1))][1])
        else:
            rendered.append(word.capitalize())
    return " ".join(rendered).strip()


def _season_type_of(label: str) -> str | None:
    """Controlled season_type for a displayed season label, or None."""
    upper = label.upper()
    for token, value in _SEASON_TYPE_ORDER:
        if token in upper:
            return value
    return None


def _split_house_and_season(title: str | None) -> tuple[str | None, str | None]:
    """Split "Rick Owens Fall 2004 Ready-to-Wear" into house and season.

    Returns (house, season_label), either of which may be None when the
    title does not carry a recognizable season phrase. Nothing is guessed:
    a title that does not match yields (None, None) and the caller falls
    back to the URL slug with a QA flag.
    """
    if not title:
        return (None, None)
    text = re.sub(r"\s+", " ", unescape(title)).strip()
    # Drop a site suffix such as "| Vogue".
    text = re.split(r"\s*\|\s*", text)[0].strip()
    match = _RX_SEASON_PHRASE.search(text)
    if not match:
        return (None, None)
    house = text[: match.start()].strip(" -:,;")
    season = re.sub(r"\s+", " ", match.group(0)).strip()
    return (house or None, season or None)


# ---------------------------------------------------------------------------
# collection page parsing
# ---------------------------------------------------------------------------


def _dedupe_notes(notes: str | None) -> str | None:
    """Collapse repeated evidence_notes fragments, preserving order.

    VogueCollectionAdapter runs the parent adapter's parse and then
    finalizes again, so the adapter stamp would otherwise appear twice.
    """
    if not notes:
        return notes
    seen: set[str] = set()
    kept: list[str] = []
    for part in str(notes).split("; "):
        fragment = part.strip()
        if not fragment or fragment in seen:
            continue
        seen.add(fragment)
        kept.append(fragment)
    return "; ".join(kept)


class VogueCollectionAdapter(VogueRunwayAdapter):
    """Collection review parsing with stable-metadata routes preferred.

    Extends fmi.capture.adapters.vogue_runway.VogueRunwayAdapter rather
    than replacing it: the parent supplies the workbook's mapping
    decisions (house feeds brand, byline designer credit feeds
    designer_names, season label kept verbatim, publication date as the
    contemporaneous evidence time) and its class-based extraction runs
    first as the base layer. This subclass then overlays JSON-LD and
    publisher meta tags on top, because the parent's CSS class selectors
    are uncalibrated guesses and cannot be calibrated
    without fetching a page robots forbids.

    Every field records which route supplied it in
    raw_json.extraction_routes, and any field that fell back to the URL
    slug also raises a QA flag, so a later calibration pass can tell
    evidence from reconstruction.
    """

    ADAPTER_VERSION = f"{VogueRunwayAdapter.ADAPTER_VERSION}+bulk{BULK_PARSER_VERSION}"

    def __init__(self, excerpt_limit: int = EVIDENCE_EXCERPT_MAX_CHARS) -> None:
        self.excerpt_limit = int(excerpt_limit)

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        base = super().parse(html, url, observed_at)
        row = dict(base.intake_row)
        qa_flags = list(base.qa_flags)
        routes: dict[str, str] = {}
        extras = _existing_extras(row)

        meta = _meta_tags(html)
        article = _article_json_ld(html) or {}

        # -- publication date: contemporaneous evidence time ------------
        published_iso: str | None = None
        published_precision: str | None = None
        published_raw: str | None = None
        for route, raw in (
            ("json_ld", article.get("datePublished")),
            ("og_meta", _first_meta(meta, _PUBLISHED_META_KEYS)),
        ):
            iso, precision = _parse_timestamp(raw if isinstance(raw, str) else None)
            if iso:
                published_iso, published_precision, published_raw = iso, precision, str(raw)
                routes["published_at"] = route
                break
        if published_iso is None:
            time_match = _RX_TIME_ELEMENT.search(html)
            if time_match:
                iso, precision = _parse_timestamp(time_match.group(1))
                if iso:
                    published_iso, published_precision = iso, precision
                    published_raw = time_match.group(1)
                    routes["published_at"] = "time_element"
        if published_iso is None and row.get("listed_at"):
            published_iso = str(row["listed_at"])
            published_precision = row.get("listed_at_precision") or (
                TimestampPrecision.DATE.value
            )
            published_raw = row.get("listed_at_raw")
            routes["published_at"] = "class_selectors"

        if published_iso:
            row["listed_at"] = published_iso
            row["listed_at_precision"] = published_precision
            row["listed_at_raw"] = published_raw or row.get("listed_at_raw")
            extras["published_at"] = published_iso
            extras["published_at_precision"] = published_precision
            extras["published_at_raw"] = published_raw
        else:
            row["listed_at"] = None
            row["listed_at_precision"] = TimestampPrecision.UNKNOWN.value
            qa_flags.append("published_at_missing")

        # -- house and season label -------------------------------------
        title = _first_meta(meta, _TITLE_META_KEYS)
        headline = article.get("headline") if isinstance(article.get("headline"), str) else None
        house, season_label = _split_house_and_season(headline)
        title_route = "json_ld"
        if house is None and season_label is None:
            house, season_label = _split_house_and_season(title)
            title_route = "og_meta"

        season_slug: str | None = None
        house_slug: str | None = None
        url_match = self.RX_URL_COLLECTION.search(url)
        if url_match:
            season_slug, house_slug = url_match.group(1).lower(), url_match.group(2).lower()

        if house:
            row["brand_raw"] = house
            row["brand"] = house
            routes["house"] = title_route
        elif row.get("brand"):
            routes["house"] = "class_selectors"
        elif house_slug:
            row["brand_raw"] = house_slug
            row["brand"] = _deslugify(house_slug)
            routes["house"] = "url_slug"
            qa_flags.append("house_from_url_slug")

        if season_label:
            row["collection_claim_raw"] = season_label
            routes["season_label"] = title_route
        elif row.get("collection_claim_raw"):
            season_label = str(row["collection_claim_raw"])
            routes["season_label"] = "class_selectors"
        elif season_slug:
            season_label = _deslugify(season_slug)
            row["collection_claim_raw"] = season_slug
            routes["season_label"] = "url_slug"
            qa_flags.append("season_from_url_slug")

        season_year: int | None = None
        if season_label:
            year_match = _RX_SEASON_YEAR.search(season_label)
            if year_match:
                season_year = int(year_match.group(0))
            elif season_slug:
                slug_year = _RX_SEASON_YEAR.search(season_slug)
                season_year = int(slug_year.group(0)) if slug_year else None
            extras["season_label_raw"] = season_label
            extras["season_year"] = season_year
            extras["season_type"] = _season_type_of(season_label)

        # -- reviewer byline (never confused with the credited designer) -
        author = _json_ld_name(article.get("author"))
        if author:
            routes["author"] = "json_ld"
        else:
            author = _first_meta(meta, _AUTHOR_META_KEYS)
            if author:
                routes["author"] = "og_meta"
            elif extras.get("author"):
                author = str(extras["author"])
                routes["author"] = "class_selectors"
        if author:
            extras["author"] = author

        # designer_names is the credited designer, which only the page's
        # own designer-credit element supplies. The reviewer byline is NOT
        # a designer credit, so nothing is copied across; a page without a
        # credit element leaves designer_names NULL.
        if row.get("designer_names"):
            routes["designer_names"] = "class_selectors"

        # -- short evidence excerpt, never the full body ----------------
        excerpt_source = _first_meta(meta, _DESCRIPTION_META_KEYS)
        excerpt_route = "og_meta"
        if not excerpt_source and isinstance(article.get("description"), str):
            excerpt_source, excerpt_route = article["description"], "json_ld"
        if not excerpt_source and row.get("description"):
            excerpt_source, excerpt_route = str(row["description"]), "class_selectors"
        if not excerpt_source:
            text = visible_text(html)
            if text:
                excerpt_source, excerpt_route = text, "visible_text"

        excerpt, truncated = truncate_excerpt(excerpt_source, self.excerpt_limit)
        row["description"] = excerpt
        if excerpt:
            routes["evidence_excerpt"] = excerpt_route
            extras["evidence_excerpt_chars"] = len(excerpt)
            extras["evidence_excerpt_truncated"] = truncated
        else:
            qa_flags.append("evidence_excerpt_missing")
        extras["evidence_excerpt_limit"] = self.excerpt_limit
        extras["evidence_full_text_stored"] = False

        # Look captions are capped for the same copyright reason.
        looks = extras.get("looks")
        if isinstance(looks, list):
            capped = []
            for look in looks:
                if isinstance(look, dict):
                    text, _ = truncate_excerpt(look.get("text"), LOOK_TEXT_MAX_CHARS)
                    capped.append({**look, "text": text})
                else:
                    capped.append(look)
            extras["looks"] = capped

        # -- document classification -------------------------------------
        # A /fashion-shows/<season>/<house> page is the review published at
        # the time of the show, so it is contemporaneous evidence. That is
        # a claim about timing, so it is checked rather than assumed: a
        # publication date well outside the season's year is retrospective,
        # and the Source Overview limitation for Vogue asks for exactly
        # that distinction.
        temporal_role = TemporalRole.CONTEMPORANEOUS.value
        document_type = DocumentType.CONTEMPORANEOUS_REVIEW.value
        if published_iso and season_year:
            published_year = int(str(published_iso)[:4])
            if abs(published_year - season_year) > 1:
                temporal_role = TemporalRole.RETROSPECTIVE.value
                document_type = DocumentType.RETROSPECTIVE.value
                qa_flags.append("published_outside_season_window")
        elif not published_iso:
            temporal_role = TemporalRole.UNDATED.value
        extras["temporal_role"] = temporal_role
        extras["document_type"] = document_type

        if season_slug and house_slug:
            row["collection_id_candidate"] = f"{house_slug}:{season_slug}"

        extras["extraction_routes"] = routes
        extras["bulk_parser"] = BULK_PARSER_VERSION
        extras["collection_url"] = url
        if not any(route in ("json_ld", "og_meta") for route in routes.values()):
            qa_flags.append("uncalibrated_selectors_only")

        row["raw_json"] = None
        set_extras(row, **extras)

        parsed = self.finalize(row, qa_flags)
        parsed.intake_row["evidence_notes"] = _dedupe_notes(
            parsed.intake_row.get("evidence_notes")
        )
        return parsed


def _existing_extras(row: dict[str, Any]) -> dict[str, Any]:
    """Decode raw_json back into a dict so it can be rebuilt in one pass."""
    if not row.get("raw_json"):
        return {}
    try:
        loaded = json.loads(row["raw_json"])
    except ValueError:
        return {}
    return dict(loaded) if isinstance(loaded, dict) else {}


def parse_collection_page(
    html: str,
    url: str,
    observed_at: datetime,
    excerpt_limit: int = EVIDENCE_EXCERPT_MAX_CHARS,
) -> ParsedObservation:
    """Parse one collection review page into a cultural-document intake row.

    Extracts the fashion house, the credited designer where the page
    states one, the season label verbatim plus a normalized season type
    and year, the publication date as the contemporaneous evidence time
    with its precision, the reviewer byline, and a SHORT evidence excerpt
    bounded by excerpt_limit. The full review body is never stored.

    This function does not fetch anything. It is the parsing half, usable
    on HTML the project holds lawfully by another route (a human's own
    browser session handed over through fmi.capture.hitl, or a licensed
    evidence copy), which is why it is usable without CollectionHarvester
    ever contacting vogue.com.
    """
    return VogueCollectionAdapter(excerpt_limit=excerpt_limit).parse(html, url, observed_at)


# ---------------------------------------------------------------------------
# harvester
# ---------------------------------------------------------------------------


@dataclass
class CollectionResult:
    """One collection review URL's outcome."""

    url: str
    observation: ParsedObservation | None = None
    http_status: int | None = None
    result_status: str = ResultStatus.SKIPPED.value
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.observation is not None


@dataclass
class SeasonResult:
    """One season index page's outcome plus every collection under it."""

    season: str
    index_url: str
    discovered: list[dict[str, str]] = field(default_factory=list)
    results: list[CollectionResult] = field(default_factory=list)
    result_status: str = ResultStatus.SKIPPED.value
    http_status: int | None = None
    qa_flags: list[str] = field(default_factory=list)
    note: str = ""

    @property
    def observations(self) -> list[ParsedObservation]:
        return [r.observation for r in self.results if r.observation is not None]

    @property
    def intake_rows(self) -> list[dict[str, Any]]:
        return [o.intake_row for o in self.observations]

    @property
    def blocked(self) -> bool:
        return self.result_status == ResultStatus.BLOCKED.value


def _plain_httpx_get(url: str) -> Any:
    """One GET with httpx's own default User-Agent and no identity games.

    No header is set to imitate a browser, and none is rotated. If a host
    refuses this request, the route stops.
    """
    import httpx

    return httpx.get(url, timeout=_FETCH_TIMEOUT_SECONDS, follow_redirects=True)


class CollectionHarvester:
    """Rate-limited, resumable harvest over a season list.

    Resumability: completed season slugs accumulate in self.completed.
    Pass done= (or the previous run's self.completed) to skip work
    already finished.

    fetch(url) -> response and the limiter are injectable so tests never
    touch the network.
    """

    def __init__(
        self,
        *,
        limiter: DomainRateLimiter | None = None,
        fetch: Callable[[str], Any] | None = None,
        base_url: str = VOGUE_BASE,
        index_base: str = FASHION_SHOWS_BASE,
        excerpt_limit: int = EVIDENCE_EXCERPT_MAX_CHARS,
        delay_seconds: float = DEFAULT_DELAY_SECONDS,
        max_collections_per_season: int | None = None,
    ) -> None:
        self.limiter = (
            limiter if limiter is not None else DomainRateLimiter(delay_seconds=delay_seconds)
        )
        self._fetch = fetch or _plain_httpx_get
        self.base_url = base_url.rstrip("/")
        self.index_base = index_base.rstrip("/")
        self.excerpt_limit = int(excerpt_limit)
        self.max_collections_per_season = max_collections_per_season
        self.completed: set[str] = set()

    # -- fetching -----------------------------------------------------

    def _get(self, url: str) -> tuple[int | None, str, str]:
        """Fetch one URL under the rate limiter, returning (status, text, note).

        A StopRoute (403 or challenge) is converted into a status-less
        failure note rather than an exception, because a stop condition is
        an outcome to record, not a crash.
        """
        try:
            response = self.limiter.fetch(url, self._fetch)
        except StopRoute as exc:
            return (403, "", f"stop condition: {exc}")
        except Exception as exc:  # transport failure after bounded retries
            return (None, "", f"{type(exc).__name__}: {exc}")
        status = getattr(response, "status_code", None)
        if not isinstance(status, int):
            status = getattr(response, "status", None)
        text = getattr(response, "text", "") or ""
        return (status if isinstance(status, int) else None, text, "")

    # -- one season ---------------------------------------------------

    def harvest_season(self, season: str, now: datetime | None = None) -> SeasonResult:
        """Harvest one season: index fetch, then collections."""
        slug = _clean_slug(season)
        index_url = season_index_urls([slug], self.index_base)[0]["url"]
        result = SeasonResult(season=slug, index_url=index_url)

        status, html, note = self._get(index_url)
        result.http_status = status
        if status != 200 or not html:
            result.result_status = (
                ResultStatus.BLOCKED.value if status in (403, 429) else ResultStatus.PARTIAL.value
            )
            result.note = note or f"season index returned HTTP {status}"
            result.qa_flags.append("season_index_unavailable")
            return result

        discovered = discover_collection_urls(html, self.base_url)
        if self.max_collections_per_season is not None:
            discovered = discovered[: self.max_collections_per_season]
        result.discovered = discovered
        if not discovered:
            result.result_status = ResultStatus.PARTIAL.value
            result.qa_flags.append("no_collection_links_found")
            return result

        observed_at = now or datetime.now(timezone.utc)
        for item in discovered:
            result.results.append(self._harvest_collection(item["url"], observed_at))

        parsed = sum(1 for r in result.results if r.ok)
        if parsed == len(result.results):
            result.result_status = ResultStatus.SUCCESS.value
            self.completed.add(slug)
        elif parsed:
            result.result_status = ResultStatus.PARTIAL.value
        else:
            result.result_status = ResultStatus.BLOCKED.value
        return result

    def _harvest_collection(self, url: str, observed_at: datetime) -> CollectionResult:
        """Fetch and parse one collection review page."""
        status, html, note = self._get(url)
        if status != 200 or not html:
            return CollectionResult(
                url=url,
                http_status=status,
                result_status=(
                    ResultStatus.BLOCKED.value
                    if status in (403, 429)
                    else ResultStatus.PARTIAL.value
                ),
                note=note or f"collection page returned HTTP {status}",
            )
        observation = parse_collection_page(html, url, observed_at, self.excerpt_limit)
        return CollectionResult(
            url=url,
            observation=observation,
            http_status=status,
            result_status=ResultStatus.SUCCESS.value,
        )

    # -- many seasons -------------------------------------------------

    def harvest(
        self,
        seasons: Iterable[str],
        done: Iterable[str] | None = None,
        now: datetime | None = None,
    ) -> Iterator[SeasonResult]:
        """Yield one SeasonResult per season, skipping seasons already done.

        Resumable in the plainest way that works: pass the previous run's
        completed set as done= and the harvest picks up where it stopped.
        Seasons already recorded in self.completed are skipped too, so
        calling harvest twice on one instance does not refetch.
        """
        already = {_clean_slug(s) for s in (done or ())} | set(self.completed)
        for season in seasons:
            slug = _clean_slug(season)
            if slug in already:
                yield SeasonResult(
                    season=slug,
                    index_url=season_index_urls([slug], self.index_base)[0]["url"],
                    result_status=ResultStatus.SKIPPED.value,
                    note="already harvested in a previous pass",
                    qa_flags=["resumed_skip"],
                )
                continue
            yield self.harvest_season(slug, now=now)

    def resume_state(self) -> dict[str, Any]:
        """Serializable progress: completed seasons."""
        return {
            "completed": sorted(self.completed),
        }

    def load_state(self, state: dict[str, Any]) -> None:
        """Restore progress produced by resume_state()."""
        self.completed = {_clean_slug(s) for s in state.get("completed", ())}
