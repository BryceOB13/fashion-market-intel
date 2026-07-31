"""Tests for the Vogue Runway collection harvester (fmi.capture.bulk.vogue_bulk).

The system now only interacts with publicly exposed, read-only search APIs
(like Algolia endpoints), not crawled pages. These tests focus on parsing
functionality for HTML content obtained through lawful means.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from fmi.capture.bulk.vogue_bulk import (
    EVIDENCE_EXCERPT_MAX_CHARS,
    LOOK_TEXT_MAX_CHARS,
    CollectionHarvester,
    discover_collection_urls,
    parse_collection_page,
    season_index_urls,
    truncate_excerpt,
)
from fmi.capture.rate_limit import DomainRateLimiter
from fmi.vocab.controlled_values import ResultStatus, TimestampPrecision

OBSERVED_AT = datetime(2026, 7, 26, 12, 0, 0, tzinfo=timezone.utc)
COLLECTION_URL = "https://www.vogue.com/fashion-shows/fall-2004-ready-to-wear/rick-owens"
INDEX_URL = "https://www.vogue.com/fashion-shows/fall-2004-ready-to-wear"

# --- season index URLs -----------------------------------------------------


def test_season_index_urls_builds_and_dedupes():
    rows = season_index_urls(
        ["fall-2004-ready-to-wear", "Resort-2025", "fall-2004-ready-to-wear"]
    )
    assert [r["url"] for r in rows] == [
        "https://www.vogue.com/fashion-shows/fall-2004-ready-to-wear",
        "https://www.vogue.com/fashion-shows/resort-2025",
    ]
    assert rows[0]["url_kind"] == "hub"
    assert rows[0]["season_slug"] == "fall-2004-ready-to-wear"


def test_season_index_urls_rejects_a_query_string():
    with pytest.raises(ValueError, match="query or fragment"):
        season_index_urls(["fall-2004-ready-to-wear?page=2"])


def test_season_index_urls_rejects_empty():
    with pytest.raises(ValueError, match="empty"):
        season_index_urls([" "])


# --- collection discovery from an index page -------------------------------

INDEX_HTML = """
<html><head>
<script type="application/ld+json">
{"@type": "ItemList", "itemListElement": [
  {"@type": "ListItem", "url": "https://www.vogue.com/fashion-shows/fall-2004-ready-to-wear/undercover"}
]}
</script>
</head><body>
<nav class="breadcrumbs"><a href="/fashion-shows">Fashion Shows</a></nav>
<div class="SummaryCollectionGrid">
  <a href="/fashion-shows/fall-2004-ready-to-wear/rick-owens">Rick Owens</a>
  <a href="/fashion-shows/fall-2004-ready-to-wear/rick-owens">Rick Owens (repeat card)</a>
  <a href="https://www.vogue.com/fashion-shows/fall-2004-ready-to-wear/maison-martin-margiela">Margiela</a>
  <a href="/fashion-shows/fall-2004-ready-to-wear/comme-des-garcons?intcid=grid">CDG with tracking</a>
  <a href="/fashion-shows/fall-2004-ready-to-wear/helmut-lang/slideshow/collection">Deep slideshow</a>
  <a href="/fashion-shows/designer/rick-owens">Designer hub</a>
  <a href="/fashion-shows/latest-shows">Latest shows</a>
  <a href="https://www.gq.com/fashion-shows/fall-2004-ready-to-wear/prada">Sister site</a>
  <a href="mailto:tips@example.com">Mail link</a>
</div>
</body></html>
"""


def test_discover_collection_urls_reads_the_hub_and_filters_navigation():
    rows = discover_collection_urls(INDEX_HTML)
    urls = [r["url"] for r in rows]
    base = "https://www.vogue.com/fashion-shows/fall-2004-ready-to-wear"
    assert f"{base}/rick-owens" in urls
    assert f"{base}/maison-martin-margiela" in urls
    # A tracking query on the href still resolves to the same collection path.
    assert f"{base}/comme-des-garcons" in urls
    # Read out of the JSON-LD ItemList, not the anchor list.
    assert f"{base}/undercover" in urls
    # Excluded: deep look paths, designer hubs, navigation, other origins.
    assert all("/slideshow/" not in u for u in urls)
    assert "https://www.vogue.com/fashion-shows/designer/rick-owens" not in urls
    assert all("gq.com" not in u for u in urls)
    # Repeat card deduplicated.
    assert len(urls) == len(set(urls))


def test_discover_collection_urls_shapes_rows_for_the_queue():
    row = next(r for r in discover_collection_urls(INDEX_HTML) if r["house_slug"] == "rick-owens")
    assert row["url_kind"] == "document"
    assert row["season_slug"] == "fall-2004-ready-to-wear"
    assert row["collection_id_candidate"] == "rick-owens:fall-2004-ready-to-wear"
    assert row["entity_hint"] == "rick-owens"


def test_discover_collection_urls_requires_a_year_in_the_season_segment():
    html = '<a href="/fashion-shows/street-style/paris">Street style</a>'
    assert discover_collection_urls(html) == []


def test_discover_collection_urls_on_empty_html():
    assert discover_collection_urls("") == []


# --- collection page parsing ----------------------------------------------

LONG_REVIEW = (
    "Rick Owens sent out a collection of shredded cashmere and draped leather that "
    "read as a deliberate argument against the season's polish. "
) * 30 + "SENTINEL_TAIL_PHRASE_NOT_FOR_STORAGE"

JSON_LD_PAGE = """
<html><head>
<meta property="og:title" content="Rick Owens Fall 2004 Ready-to-Wear Collection | Vogue">
<meta property="og:description" content="A short publisher-supplied summary of the review.">
<script type="application/ld+json">
{
  "@type": "NewsArticle",
  "headline": "Rick Owens Fall 2004 Ready-to-Wear Collection",
  "datePublished": "2004-02-28T09:30:00.000Z",
  "author": {"@type": "Person", "name": "Sarah Mower"},
  "description": "A short publisher-supplied summary of the review."
}
</script>
</head><body>
<div class="designer-credit">Designer: Rick Owens</div>
<div class="review-text">%s</div>
<div class="look">Look 1: black shearling</div>
</body></html>
""" % LONG_REVIEW

OG_ONLY_PAGE = """
<html><head>
<meta property="og:title" content="Maison Martin Margiela Fall 2006 Couture">
<meta property="article:published_time" content="2006-07-05">
<meta name="parsely-author" content="Nicole Phelps">
<meta name="description" content="Margiela's artisanal line, reworked.">
</head><body><p>Body copy.</p></body></html>
"""

TIME_ELEMENT_PAGE = """
<html><head><meta property="og:title" content="Undercover Spring 2015 Menswear"></head>
<body>
<time datetime="2014-06-27T14:00:00Z">June 27, 2014</time>
<p>Jun Takahashi showed a collection of layered tailoring.</p>
</body></html>
"""

CLASS_ONLY_PAGE = """
<html><body>
<h1 class="collection-house">Comme des Garcons</h1>
<h2 class="collection-season">Spring 2013 Ready-to-Wear</h2>
<div class="designer-credit">Designer: Rei Kawakubo</div>
<div class="byline">By Tim Blanks</div>
<time datetime="2012-09-29">September 29, 2012</time>
<div class="review-text">A collection of two-dimensional flat shapes.</div>
<div class="look">Look 3: flat pink shape</div>
</body></html>
"""

SLUG_ONLY_PAGE = "<html><body><p>Nothing machine readable here.</p></body></html>"


def _extras(observation) -> dict:
    return json.loads(observation.intake_row["raw_json"])


def test_json_ld_route_populates_house_season_designer_and_published_at():
    parsed = parse_collection_page(JSON_LD_PAGE, COLLECTION_URL, OBSERVED_AT)
    row = parsed.intake_row
    extras = _extras(parsed)

    assert row["brand"] == "Rick Owens"
    assert row["brand_raw"] == "Rick Owens"
    assert row["collection_claim_raw"] == "Fall 2004 Ready-to-Wear"
    assert row["designer_names"] == "Rick Owens"
    assert row["listed_at"] == "2004-02-28T09:30:00+00:00"
    assert row["listed_at_precision"] == TimestampPrecision.EXACT.value
    assert extras["published_at"] == "2004-02-28T09:30:00+00:00"
    assert extras["published_at_precision"] == TimestampPrecision.EXACT.value
    assert extras["season_year"] == 2004
    assert extras["season_type"] == "fall_winter"
    assert extras["author"] == "Sarah Mower"
    assert row["collection_id_candidate"] == "rick-owens:fall-2004-ready-to-wear"


def test_extraction_route_is_recorded_per_field():
    parsed = parse_collection_page(JSON_LD_PAGE, COLLECTION_URL, OBSERVED_AT)
    routes = _extras(parsed)["extraction_routes"]
    assert routes["published_at"] == "json_ld"
    assert routes["house"] == "json_ld"
    assert routes["season_label"] == "json_ld"
    assert routes["author"] == "json_ld"
    assert routes["designer_names"] == "class_selectors"
    assert routes["evidence_excerpt"] == "og_meta"
    assert "uncalibrated_selectors_only" not in parsed.qa_flags


def test_date_only_publication_carries_date_precision_from_meta_route():
    url = "https://www.vogue.com/fashion-shows/fall-2006-couture/maison-martin-margiela"
    parsed = parse_collection_page(OG_ONLY_PAGE, url, OBSERVED_AT)
    row = parsed.intake_row
    extras = _extras(parsed)
    assert row["listed_at"] == "2006-07-05"
    assert row["listed_at_precision"] == TimestampPrecision.DATE.value
    assert extras["extraction_routes"]["published_at"] == "og_meta"
    assert extras["extraction_routes"]["house"] == "og_meta"
    assert row["brand"] == "Maison Martin Margiela"
    assert row["collection_claim_raw"] == "Fall 2006 Couture"
    assert extras["season_type"] == "couture"
    assert extras["author"] == "Nicole Phelps"
    # No designer-credit element on the page, so the field stays NULL
    # rather than borrowing the reviewer's name.
    assert row["designer_names"] is None


def test_time_element_route_supplies_publication_date():
    url = "https://www.vogue.com/fashion-shows/spring-2015-menswear/undercover"
    parsed = parse_collection_page(TIME_ELEMENT_PAGE, url, OBSERVED_AT)
    extras = _extras(parsed)
    assert extras["extraction_routes"]["published_at"] == "time_element"
    assert parsed.intake_row["listed_at"] == "2014-06-27T14:00:00+00:00"
    assert extras["season_type"] == "menswear"
    assert extras["season_year"] == 2015


def test_class_selector_route_is_flagged_as_uncalibrated():
    url = "https://www.vogue.com/fashion-shows/spring-2013-ready-to-wear/comme-des-garcons"
    parsed = parse_collection_page(CLASS_ONLY_PAGE, url, OBSERVED_AT)
    row = parsed.intake_row
    extras = _extras(parsed)
    routes = extras["extraction_routes"]
    assert routes["house"] == "class_selectors"
    assert routes["season_label"] == "class_selectors"
    assert routes["published_at"] == "time_element"
    assert routes["author"] == "class_selectors"
    assert row["brand"] == "Comme des Garcons"
    assert row["designer_names"] == "Rei Kawakubo"
    assert extras["author"] == "Tim Blanks"
    assert "uncalibrated_selectors_only" in parsed.qa_flags


def test_url_slug_fallback_is_flagged_and_never_silent():
    parsed = parse_collection_page(SLUG_ONLY_PAGE, COLLECTION_URL, OBSERVED_AT)
    row = parsed.intake_row
    extras = _extras(parsed)
    assert row["brand"] == "Rick Owens"
    assert row["brand_raw"] == "rick-owens"
    assert extras["extraction_routes"]["house"] == "url_slug"
    assert "house_from_url_slug" in parsed.qa_flags
    assert "season_from_url_slug" in parsed.qa_flags
    assert "published_at_missing" in parsed.qa_flags
    assert row["listed_at"] is None
    assert row["listed_at_precision"] == TimestampPrecision.UNKNOWN.value
    assert extras["temporal_role"] == "undated"


# --- copyright: excerpt only ----------------------------------------------


def test_excerpt_is_truncated_to_the_documented_limit():
    # Both publisher-supplied summaries must go, not just the og:description:
    # the JSON-LD block carries the same short summary, and while either one
    # is present the parser correctly prefers it and never reaches the long
    # review body that this test exists to truncate.
    page = JSON_LD_PAGE.replace(
        '<meta property="og:description" content="A short publisher-supplied summary of the review.">',
        "",
    ).replace(
        '  "description": "A short publisher-supplied summary of the review."\n',
        "",
    ).replace(
        '"author": {"@type": "Person", "name": "Sarah Mower"},',
        '"author": {"@type": "Person", "name": "Sarah Mower"}',
    )
    parsed = parse_collection_page(page, COLLECTION_URL, OBSERVED_AT)
    row = parsed.intake_row
    extras = _extras(parsed)
    assert row["description"] is not None
    assert len(row["description"]) <= EVIDENCE_EXCERPT_MAX_CHARS
    assert extras["evidence_excerpt_truncated"] is True
    assert extras["evidence_excerpt_limit"] == EVIDENCE_EXCERPT_MAX_CHARS
    assert extras["evidence_excerpt_chars"] == len(row["description"])
    assert extras["extraction_routes"]["evidence_excerpt"] == "class_selectors"


def test_full_review_body_is_never_stored_anywhere_on_the_row():
    page = JSON_LD_PAGE.replace(
        '<meta property="og:description" content="A short publisher-supplied summary of the review.">',
        "",
    )
    parsed = parse_collection_page(page, COLLECTION_URL, OBSERVED_AT)
    serialized = json.dumps(parsed.intake_row, default=str)
    assert "SENTINEL_TAIL_PHRASE_NOT_FOR_STORAGE" not in serialized
    assert len(serialized) < len(LONG_REVIEW)
    assert _extras(parsed)["evidence_full_text_stored"] is False


def test_excerpt_limit_is_configurable_downward():
    parsed = parse_collection_page(CLASS_ONLY_PAGE, COLLECTION_URL, OBSERVED_AT, excerpt_limit=40)
    assert len(parsed.intake_row["description"]) <= 40
    assert _extras(parsed)["evidence_excerpt_limit"] == 40


def test_look_captions_are_capped_too():
    long_look = "x" * (LOOK_TEXT_MAX_CHARS + 500)
    page = CLASS_ONLY_PAGE.replace("Look 3: flat pink shape", f"Look 3: {long_look}")
    parsed = parse_collection_page(page, COLLECTION_URL, OBSERVED_AT)
    looks = _extras(parsed)["looks"]
    assert looks
    assert all(len(look["text"]) <= LOOK_TEXT_MAX_CHARS for look in looks)


def test_truncate_excerpt_never_exceeds_the_limit_including_the_marker():
    text, truncated = truncate_excerpt("word " * 300, 100)
    assert truncated is True
    assert len(text) <= 100
    short, untruncated = truncate_excerpt("  a  short   line ", 100)
    assert short == "a short line"
    assert untruncated is False
    assert truncate_excerpt(None) == (None, False)
    assert truncate_excerpt("   ") == (None, False)


# --- fact separation ------------------------------------------------------


def test_a_review_row_never_carries_price_or_sale_facts():
    parsed = parse_collection_page(JSON_LD_PAGE, COLLECTION_URL, OBSERVED_AT)
    row = parsed.intake_row
    for column in (
        "asking_price",
        "sold_price",
        "original_price",
        "sold_at",
        "sold_at_raw",
        "sold_at_precision",
    ):
        assert row[column] is None, column
    assert row["source_record_type"] == "collection_review"


def test_publication_far_from_the_season_is_marked_retrospective():
    page = JSON_LD_PAGE.replace("2004-02-28T09:30:00.000Z", "2021-11-02T09:30:00.000Z")
    parsed = parse_collection_page(page, COLLECTION_URL, OBSERVED_AT)
    extras = _extras(parsed)
    assert extras["temporal_role"] == "retrospective"
    assert extras["document_type"] == "retrospective"
    assert "published_outside_season_window" in parsed.qa_flags


def test_contemporaneous_review_is_the_default_classification():
    parsed = parse_collection_page(JSON_LD_PAGE, COLLECTION_URL, OBSERVED_AT)
    extras = _extras(parsed)
    assert extras["temporal_role"] == "contemporaneous"
    assert extras["document_type"] == "contemporaneous_review"


def test_adapter_stamp_is_not_duplicated_in_evidence_notes():
    parsed = parse_collection_page(JSON_LD_PAGE, COLLECTION_URL, OBSERVED_AT)
    notes = parsed.intake_row["evidence_notes"].split("; ")
    assert len(notes) == len(set(notes))