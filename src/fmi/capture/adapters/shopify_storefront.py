"""Shopify public storefront adapter: brand-direct, live retail product records.

    WHY THIS ADAPTER AND NOT THE ARCHIVE

This replaces the SSENSE-via-Wayback retail route, which is retired. The
archive route was stale by construction and has no automated origin route
behind it. Brand-direct is live, needs no
key or session, and carries strictly more: `compare_at_price` is a
markdown signal, `available` is a stock/velocity signal, `published_at`
is a new-arrival signal, and `body_html` carries fibre composition and
country of origin in the same blob as the marketing prose -- which is the
only place in this corpus where a brand's manufacturing claim and its
marketing claim can be read against each other at product grain.

    ONE PAYLOAD, MANY ROWS

`/products.json` answers with `{"products": [...]}`. `parse_all()` is the
real entry point and returns one ParsedObservation per product.
`parse()` exists to satisfy the SourceAdapter contract and handles the
single-product shapes only (`{"product": {...}}`, which is what
`/products/{handle}.json` returns, or a one-element products array);
handed a multi-product page it raises rather than silently returning the
first row and dropping the rest.

    CALIBRATED 2026-08-05 AGAINST LIVE FETCHES FROM EIGHT BRANDS

Every rule below was measured on `?limit=12` pulls from eight brand
storefronts fetched 2026-08-05 (96 products, 612 variants). Those
captures are not redistributed; the fixtures under
tests/fixtures/shopify_storefront/ are synthetic payloads in the same
shape that reproduce each measured behaviour.

    MARKDOWN SEMANTICS -- compare_at_price IS NOT SIMPLY "NULL OR MSRP"

The ask is what the shop charges now; `compare_at_price` is supposed to
be the pre-markdown retail. Measured 2026-08-05 across 612 variants, the
field takes five distinct shapes and only one of them is a markdown:

    null      291 variants  3sixteen, Taylor Stitch, Story mfg, Corridor
    > price   209 variants  a real markdown (ALD, Universal Works, Corridor)
    == price   32 variants  Alex Mill ships compare_at == price on every
                            undiscounted variant. A no-op badge.
    == 0.00    77 variants  Wax London ships "0.00" as its not-marked-down
                            sentinel. Zero is not an original price.
    < price     5 variants  one jacket: price 1395.00, compare_at 315.16.
                            Incoherent as an original.

So original_price is written ONLY when compare_at parses strictly greater
than price. The other four shapes are discarded from the price columns,
preserved raw in extras, and flagged. Treating "0.00" or an equal value
as an original price would fabricate a 100% or 0% discount across two
whole brands; treating 315.16 as the original of a 1395.00 jacket would
fabricate a negative one.

    THE CURRENCY THE PAYLOAD DOES NOT CARRY

Verified 2026-08-05: `/products.json` contains no currency field
anywhere -- the strings "currency", "USD", "GBP" and "EUR" each occur
zero times in corridornyc.com's full response. Prices are bare decimals
in the shop's own default currency, which is stated only at
`/meta.json`. Those readings live in fmi.capture.brands.live_retail and
this adapter takes currency from there. A host with no registry entry
raises AdapterContractError instead of defaulting to USD: Norse Projects
quotes DKK, and a USD default would overstate that brand roughly 6x.

    WHY THE VENDOR FIELD IS NOT THE BRAND

Measured 2026-08-05: one shop's 250 products carried 20 distinct vendor
values, and only 25 products named the shop itself; a second shop ships
maker names alongside its own. On these shops `vendor` names the mill or
the maker, which
makes it a real manufacturing signal (kept in extras as vendor_raw) and a
disastrous brand key. The brand column comes from the registry.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

from fmi.capture.adapters.base import (
    AdapterContractError,
    ParsedObservation,
    SourceAdapter,
    infer_size_system,
    set_extras,
    visible_text,
)
from fmi.capture.brands.live_retail import LiveRetailBrand, brand_for_host
from fmi.vocab.controlled_values import (
    CaptureMethod,
    ListedAtPrecision,
    ListingStatus,
    SourceRecordType,
    TimestampPrecision,
)

# ---------------------------------------------------------------------------
# body_html: composition, origin, marketing prose
#
# These three come out of one HTML blob with no markup separating them
# (verified on a live storefront: marketing prose, "82% Cotton 17%
# Polyamide 1% Elastane", construction notes and "Made in Portugal" arrive
# as a single continuous run of text). So the split is
# lexical, and the lexicons below are the contract. Anything the lexicons
# do not recognise is recorded as unmatched rather than guessed at -- a
# wrong fibre or a wrong country is worse than a missing one.
# ---------------------------------------------------------------------------


# Head nouns that name a fibre or a hide. A composition phrase is read as
# "<qualifiers> <head>", so "Baby Alpaca", "Recycled Polyamide", "Virgin
# Wool" and "textured organic cotton" all resolve while fabric *names*
# (denim, poplin, chambray, jersey, twill) deliberately do not: those are
# constructions, not fibre content, and letting them head a match would
# report "denim" as a fibre.
FIBER_HEADS: frozenset[str] = frozenset(
    {
        # cellulosics
        "cotton", "linen", "flax", "hemp", "ramie", "jute", "bamboo",
        # protein
        "wool", "lambswool", "merino", "cashmere", "mohair", "alpaca",
        "angora", "silk", "yak", "camel", "vicuna", "shetland",
        # regenerated
        "viscose", "rayon", "modal", "lyocell", "tencel", "cupro",
        "acetate", "triacetate", "bemberg",
        # synthetics
        "polyester", "polyamide", "nylon", "elastane", "spandex", "lycra",
        "acrylic", "polyurethane", "polypropylene", "aramid", "elastodiene",
        "rubber",
        # hides and fills
        "leather", "suede", "shearling", "calfskin", "lambskin", "goatskin",
        "cowhide", "down", "feather", "feathers", "kapok",
    }
)

# Words that may sit in front of a head noun and still belong to the fibre
# name. Anything not here and not a head simply is not walked past.
_FIBER_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "a", "an", "and", "with", "from", "of", "in", "for", "is",
        "our", "this", "that", "made", "content", "fabric", "shell",
        "lining", "body", "approx", "approximately", "or", "to", "by",
    }
)

# Countries and territories that appear in apparel origin claims. Matching
# is longest-prefix so "New Zealand" beats "New" and "United Kingdom"
# beats "United". A tail that matches nothing here is recorded unmatched:
# "bench made in Calder's Westbridge factory" (the shape was measured
# 2026-08-05; the names here are invented) must not become
# made_in="Calder's".
ORIGIN_COUNTRIES: tuple[str, ...] = (
    "United States of America", "United States", "USA", "U.S.A.", "US",
    "America", "United Kingdom", "Great Britain", "UK", "England",
    "Scotland", "Wales", "Northern Ireland", "Ireland",
    "Italy", "Portugal", "Spain", "France", "Germany", "Austria",
    "Switzerland", "Netherlands", "Holland", "Belgium", "Denmark",
    "Sweden", "Norway", "Finland", "Iceland", "Poland", "Czech Republic",
    "Czechia", "Slovakia", "Slovenia", "Croatia", "Serbia", "Hungary",
    "Romania", "Bulgaria", "Greece", "Lithuania", "Latvia", "Estonia",
    "Ukraine", "Moldova", "Turkey", "Georgia", "Armenia",
    "Morocco", "Tunisia", "Egypt", "Kenya", "Ethiopia", "Madagascar",
    "Mauritius", "South Africa", "Lesotho", "Ghana", "Nigeria", "Senegal",
    "India", "Pakistan", "Bangladesh", "Sri Lanka", "Nepal", "Bhutan",
    "China", "Japan", "South Korea", "Korea", "Taiwan", "Hong Kong",
    "Mongolia", "Vietnam", "Viet Nam", "Cambodia", "Laos", "Thailand",
    "Indonesia", "Philippines", "Malaysia", "Myanmar", "Burma",
    "Uzbekistan", "Kyrgyzstan", "Israel", "Jordan", "Lebanon",
    "Peru", "Bolivia", "Ecuador", "Colombia", "Brazil", "Argentina",
    "Chile", "Uruguay", "Paraguay", "Mexico", "Guatemala", "El Salvador",
    "Honduras", "Nicaragua", "Costa Rica", "Dominican Republic", "Haiti",
    "Canada", "Australia", "New Zealand",
)

# Canonical display for the aliases above. The raw claim is always kept
# beside the normalized value, so nothing is lost by normalizing.
_COUNTRY_ALIASES: dict[str, str] = {
    "usa": "United States",
    "u.s.a.": "United States",
    "us": "United States",
    "america": "United States",
    "united states of america": "United States",
    "uk": "United Kingdom",
    "great britain": "United Kingdom",
    "holland": "Netherlands",
    "czechia": "Czech Republic",
    "viet nam": "Vietnam",
    "burma": "Myanmar",
}

# Markers that claim where the GARMENT was made. Knitting and cut-and-sew
# are garment construction, so they belong here.
_GARMENT_ORIGIN_MARKERS: tuple[str, ...] = (
    "made with care in", "made with love in", "made by hand in",
    "hand made in", "hand-made in", "handmade in",
    "hand crafted in", "hand-crafted in", "handcrafted in",
    "cut and sewn in", "cut & sewn in",
    "made in", "manufactured in", "produced in", "assembled in",
    "sewn in", "stitched in", "tailored in", "constructed in",
    "knitted in", "knit in", "crafted in", "bench made in",
)

# Markers that claim where the FABRIC came from. Measured 2026-08-05 on
# 3sixteen's Vacation Shirt, whose body says the rayon is "woven in Japan"
# and the shirt is "Made in India". Both are true and they are different
# facts; folding the mill's country into made_in would be a conflation of
# exactly the kind this codebase refuses elsewhere for prices.
_FABRIC_ORIGIN_MARKERS: tuple[str, ...] = (
    "woven in", "hand woven in", "handwoven in", "loomed in",
    "milled in", "spun in", "dyed in", "tanned in", "grown in",
    "sourced from", "fabric from",
)


def _marker_rx(markers: tuple[str, ...]) -> re.Pattern[str]:
    """One alternation over origin markers, longest first.

    Longest-first matters: with "made in" ahead of "made with care in" the
    engine would still backtrack correctly here, but ordering by length
    removes the question entirely.
    """
    ordered = sorted(markers, key=len, reverse=True)
    alt = "|".join(re.escape(m).replace(r"\ ", r"[\s\-]+") for m in ordered)
    # 64 characters of tail, because the country is not always the next
    # word: "Made in a family owned factory in <town>, Italy" (shape
    # measured 2026-08-05) needs 46. The tail is cut at the
    # first sentence break in _origin_tail() so a country named in the
    # NEXT sentence can never be attributed to this claim.
    return re.compile(rf"\b({alt})\s+(?:the\s+)?([^\n•]{{1,64}})", re.IGNORECASE)


def _origin_tail(raw_tail: str) -> str:
    """Cut an origin claim's tail at the first sentence end.

    Splitting on "period followed by space or end" rather than on any
    period keeps "U.S.A." intact while stopping "Made in our studio.
    Fabric from Italy" from resolving to Italy.
    """
    return re.split(r"\.(?:\s|$)", raw_tail)[0]


RX_GARMENT_ORIGIN: re.Pattern[str] = _marker_rx(_GARMENT_ORIGIN_MARKERS)
RX_FABRIC_ORIGIN: re.Pattern[str] = _marker_rx(_FABRIC_ORIGIN_MARKERS)

RX_PERCENT: re.Pattern[str] = re.compile(r"(\d{1,3}(?:[.,]\d{1,2})?)\s*%")
# A fill ratio written as a range -- a down parka's "Down: 90-10% European
# duck down" (shape measured 2026-08-05) -- is not a single
# share. Reading the "10%" out of it would report a 90/10 down-to-feather
# fill as a garment that is one tenth down. Ranges are refused and
# recorded, never halved or rounded into a share.
RX_PERCENT_RANGE_LEAD: re.Pattern[str] = re.compile(r"\d\s*[-–—/]\s*$")
# Fabric weight tokens sit between the percentage and the fibre on some
# shops ("100% 280g textured organic cotton", Wax London 2026-08-05), so
# they are scrubbed out of the candidate span before tokenizing.
RX_WEIGHT_TOKEN: re.Pattern[str] = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*-?\s*(?:g|gm|gsm|oz|ozs|kg|lb|lbs|denier|dtex)\b\.?",
    re.IGNORECASE,
)
RX_WORD: re.Pattern[str] = re.compile(r"[A-Za-z][A-Za-z'’\-]*")

# A fibre name is looked for in the run of text after the percentage, up
# to the next percentage, the next punctuation break, or this many
# characters -- whichever comes first. 48 was chosen against the fixtures:
# it reaches "Merino Wool" in Corridor's unpunctuated "5% Merino Wool
# Scenic jacqaurd knit..." without reaching for a head noun a sentence away.
FIBER_SPAN_CHARS: int = 48
_SPAN_BREAKS = ".,;:!?•|()[]{}\n\r\t\"“”"


@dataclass(frozen=True)
class FiberShare:
    """One "NN% Fibre" claim, with the exact source text it came from."""

    percent: float
    material: str
    raw: str

    def as_text(self) -> str:
        pct = f"{self.percent:g}"
        return f"{pct}% {self.material}"


@dataclass
class BodyFacts:
    """What body_html yields once composition and origin are lifted out.

    marketing_text is the residue on purpose: it is the prose a brand
    chose to write once the two verifiable claims are removed, which is
    the side of the manufacturing-vs-marketing comparison that is not
    checkable. Size charts and shipping boilerplate are NOT stripped --
    ALD and Universal Works both append full measurement tables to
    body_html, and removing those is a separate normalization decision,
    not something this parser should do silently.
    """

    materials: list[FiberShare] = field(default_factory=list)
    materials_text: str | None = None
    made_in: str | None = None
    made_in_claims: list[str] = field(default_factory=list)
    fabric_origin_claims: list[str] = field(default_factory=list)
    marketing_text: str = ""
    body_text: str = ""
    unmatched_percent_spans: list[str] = field(default_factory=list)
    refused_percent_ranges: list[str] = field(default_factory=list)
    """Percent ranges kept separate from unmatched spans: the fibre WAS
    recognised there, it is the share that could not be read."""
    unmatched_origin_claims: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    @property
    def materials_percent_total(self) -> float | None:
        if not self.materials:
            return None
        return round(sum(f.percent for f in self.materials), 2)


def _span_end(text: str, start: int, next_percent: int | None) -> int:
    """Where a fibre-name candidate span stops."""
    limit = min(start + FIBER_SPAN_CHARS, len(text))
    if next_percent is not None:
        limit = min(limit, next_percent)
    for i in range(start, limit):
        if text[i] in _SPAN_BREAKS:
            return i
    return limit


def _fiber_name_in_span(span: str) -> tuple[str, int] | None:
    """Return (name, end offset within span) for the last fibre head, or None.

    The head is taken as the LAST recognised fibre word in the span so
    that "Baby Alpaca" and "Merino Wool" keep their qualifier, and the
    name is grown leftwards over at most three further words, stopping at
    any connective. Nothing is returned when no head is present: "20% off"
    must not produce a fibre.
    """
    # Blank the weight token out with the same number of spaces rather than
    # deleting it, so every offset below still indexes the original span and
    # marketing_text's cut points stay exact.
    scrubbed = RX_WEIGHT_TOKEN.sub(lambda m: " " * len(m.group(0)), span)
    words = [
        (m.group(0), m.start(), m.end())
        for m in RX_WORD.finditer(scrubbed)
        if len(m.group(0)) > 1
    ]
    head_index = None
    for i, (word, _s, _e) in enumerate(words):
        if word.lower().strip("-'’") in FIBER_HEADS:
            head_index = i
    if head_index is None:
        return None
    start_index = head_index
    for j in range(head_index - 1, max(-1, head_index - 4), -1):
        candidate = words[j][0].lower().strip("-'’")
        if candidate in _FIBER_STOPWORDS:
            break
        start_index = j
    name = " ".join(w for w, _s, _e in words[start_index : head_index + 1])
    return name, words[head_index][2]


@dataclass(frozen=True)
class _CountryHit:
    canonical: str
    raw: str
    start: int
    end: int


def _match_country(tail: str) -> _CountryHit | None:
    """First country named in an origin claim's tail, or None.

    The country is not always the first token: one shop writes "Made in
    <town>, Italy in a family-owned factory" (measured 2026-08-05),
    so a prefix-only match would throw that claim away. Searching the
    whole tail and taking the earliest hit picks up the city-then-country
    form while still refusing "bench made in Calder's Westbridge
    factory", which names no country at all.

    The trailing guard is (?![\\w-]) rather than \\b so that
    "Japan-exclusive" does not resolve to Japan -- an adjectival mention
    is not an origin claim.
    """
    cleaned = tail.strip()
    best: _CountryHit | None = None
    for country in ORIGIN_COUNTRIES:
        match = re.search(
            rf"\b{re.escape(country)}(?![\w-])", cleaned, re.IGNORECASE
        )
        if match is None:
            continue
        hit = _CountryHit(
            canonical=_COUNTRY_ALIASES.get(country.lower(), country),
            raw=match.group(0),
            start=match.start(),
            end=match.end(),
        )
        # Earliest wins; on a tie the longer name wins, so "New Zealand"
        # beats "New" and "United Kingdom" beats "United".
        if (
            best is None
            or hit.start < best.start
            or (hit.start == best.start and len(hit.raw) > len(best.raw))
        ):
            best = hit
    return best


def parse_body_html(body_html: str | None) -> BodyFacts:
    """Split one Shopify body_html into composition, origin and prose.

    Calibrated 2026-08-05 against live bodies from Corridor NYC, Wax
    London, Taylor Stitch, 3sixteen, Story mfg, Alex Mill, Universal
    Works and Aime Leon Dore. An empty or markup-only body returns an
    empty BodyFacts rather than raising: a brand that writes no copy is a
    fact about that brand, not a parse failure.
    """
    facts = BodyFacts()
    if not body_html or not body_html.strip():
        facts.flags.append("body_html_empty")
        return facts

    text = visible_text(body_html)
    facts.body_text = text
    if not text:
        facts.flags.append("body_html_no_visible_text")
        return facts

    cut_spans: list[tuple[int, int]] = []

    # --- composition -------------------------------------------------------
    percent_matches = list(RX_PERCENT.finditer(text))
    for i, match in enumerate(percent_matches):
        try:
            percent = float(match.group(1).replace(",", "."))
        except ValueError:
            continue
        if not 0 < percent <= 100:
            continue
        if RX_PERCENT_RANGE_LEAD.search(text[max(0, match.start() - 8) : match.start()]):
            facts.refused_percent_ranges.append(
                text[max(0, match.start() - 8) : match.end() + 24].strip()
            )
            if "percent_range_refused" not in facts.flags:
                facts.flags.append("percent_range_refused")
            continue
        next_start = (
            percent_matches[i + 1].start() if i + 1 < len(percent_matches) else None
        )
        span_start = match.end()
        span_stop = _span_end(text, span_start, next_start)
        span = text[span_start:span_stop]
        found = _fiber_name_in_span(span)
        if found is None:
            residue = span.strip()
            if residue:
                facts.unmatched_percent_spans.append(f"{match.group(0)}{span}".strip())
            continue
        name, name_end = found
        raw = text[match.start() : span_start + name_end]
        share = FiberShare(percent=percent, material=name, raw=raw.strip())
        # Shops repeat the composition verbatim between a bullet list and a
        # care paragraph -- Alex Mill states "100% cotton" twice in one body
        # and Universal Works states "100% organic cotton" once cased each
        # way (measured 2026-08-05). An exact repeat is one claim restated,
        # not a second fabric, so it collapses. Taylor Stitch's shell
        # "100% cotton" plus pocketing "100% organic cotton" differ in name
        # and both survive, which is the case this must not break.
        key = (share.percent, share.material.strip().lower())
        if key in {(f.percent, f.material.strip().lower()) for f in facts.materials}:
            if "composition_restated_in_body" not in facts.flags:
                facts.flags.append("composition_restated_in_body")
        else:
            facts.materials.append(share)
        # The cut happens either way: a restated composition is still
        # composition and does not belong in the marketing residue.
        cut_spans.append((match.start(), span_start + name_end))

    if facts.materials:
        facts.materials_text = ", ".join(f.as_text() for f in facts.materials)
        total = facts.materials_percent_total
        # Not an error condition. Taylor Stitch states shell and pocketing
        # as two separate 100% claims in one body (measured 2026-08-05), so
        # a total of 200 means "two fabrics declared", not "bad parse". The
        # flag exists so a consumer can decide, not so this parser can.
        if total is not None and not 99.0 <= total <= 101.0:
            facts.flags.append("composition_total_not_100")
    else:
        facts.flags.append("no_composition_stated")
    if facts.unmatched_percent_spans:
        facts.flags.append("percent_span_without_fiber")

    # --- origin ------------------------------------------------------------
    for match in RX_GARMENT_ORIGIN.finditer(text):
        tail = _origin_tail(match.group(2))
        hit = _match_country(tail)
        if hit is None:
            facts.unmatched_origin_claims.append(match.group(0).strip())
            continue
        lead = len(tail) - len(tail.lstrip())
        claim_end = match.start(2) + lead + hit.end
        facts.made_in_claims.append(text[match.start() : claim_end].strip())
        if facts.made_in is None:
            facts.made_in = hit.canonical
        elif facts.made_in != hit.canonical:
            if "origin_claims_conflict" not in facts.flags:
                facts.flags.append("origin_claims_conflict")
        cut_spans.append((match.start(), claim_end))

    for match in RX_FABRIC_ORIGIN.finditer(text):
        tail = _origin_tail(match.group(2))
        hit = _match_country(tail)
        if hit is None:
            continue
        lead = len(tail) - len(tail.lstrip())
        claim_end = match.start(2) + lead + hit.end
        # Fabric origin is kept apart from made_in by construction. It is
        # never promoted into made_in, not even when made_in is missing:
        # where the cloth was milled is not where the garment was made.
        facts.fabric_origin_claims.append(text[match.start() : claim_end].strip())
        cut_spans.append((match.start(), claim_end))

    if facts.made_in is None:
        facts.flags.append("no_origin_stated")
    if facts.unmatched_origin_claims:
        facts.flags.append("origin_claim_without_known_country")

    # --- marketing residue -------------------------------------------------
    facts.marketing_text = _cut(text, cut_spans)
    return facts


def _cut(text: str, spans: list[tuple[int, int]]) -> str:
    """Remove character spans, then tidy each surviving line."""
    if not spans:
        return text
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    out: list[str] = []
    cursor = 0
    for start, end in merged:
        out.append(text[cursor:start])
        cursor = end
    out.append(text[cursor:])
    joined = "".join(out)
    lines = []
    for line in joined.split("\n"):
        tidy = re.sub(r"\s+", " ", line).strip()
        tidy = re.sub(r"^[\s,;:.\-•|]+", "", tidy)
        tidy = re.sub(r"\s+([,;.])", r"\1", tidy)
        if tidy:
            lines.append(tidy)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# tags
# ---------------------------------------------------------------------------

# Season codes in the shapes brands write them in tags (shapes measured
# 2026-08-05; the examples are invented):
# "AW26", "SS26:DROP 3", "PS26", "SP26-1", "plan-season-SS25", "b_ss25_wave2",
# "PF26CORE". The trailing boundary is "not another digit" rather than a word
# boundary precisely so "PF26CORE" resolves.
RX_SEASON_CODE: re.Pattern[str] = re.compile(
    r"(?:^|[^A-Za-z0-9])((?:SS|AW|FW|PF|PS|SP|CR|RE)\d{2})(?!\d)", re.IGNORECASE
)
RX_TAG_FACET: re.Pattern[str] = re.compile(r"^([A-Za-z][A-Za-z _&\-]*):\s*(.+)$")
# Per-product gender signal. Brand-level department focus lives in the
# registry and is never written into a row -- it is not a product fact.
_TAG_DEPARTMENT: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(mens|men|menswear|feed-gender-male|gender[_:-]?male)$", re.I), "Men"),
    (
        re.compile(r"^(womens|women|womenswear|feed-gender-female|gender[_:-]?female)$", re.I),
        "Women",
    ),
)


class ShopifyStorefrontAdapter(SourceAdapter):
    """One /products.json payload -> one intake row per product."""

    SOURCE: ClassVar[str] = "Shopify brand storefront"
    ADAPTER_VERSION: ClassVar[str] = "2026.08.1"
    # Plain GET of a public JSON document. No browser, no script execution,
    # no client state: the row cannot depend on a rendered DOM.
    CAPTURE_METHOD: ClassVar[str] = CaptureMethod.HTTP_GET.value
    SOURCE_RECORD_TYPE: ClassVar[str] = SourceRecordType.PRODUCT.value

    def __init__(self, brand: LiveRetailBrand | None = None) -> None:
        """`brand` overrides host resolution; normally leave it unset.

        The no-argument form keeps this constructible the same way every
        other adapter is. When brand is None the registry is consulted
        with the fetched URL's host, and an unknown host is a refusal.
        """
        self.brand = brand

    # --- entry points ------------------------------------------------------

    def parse_all(
        self, payload: str | dict, url: str, observed_at: datetime
    ) -> list[ParsedObservation]:
        """Every product in one /products.json page, in payload order."""
        doc = self._load(payload, url)
        products = doc.get("products")
        if not isinstance(products, list) or not products:
            raise AdapterContractError(
                f"{self.SOURCE}: {url} carries no products array; a page with "
                "no products is an empty or broken fetch, not zero rows"
            )
        brand = self._resolve_brand(url)
        return [
            self._parse_product(product, brand, url, observed_at, position)
            for position, product in enumerate(products)
        ]

    def parse(
        self, html: str, url: str, observed_at: datetime
    ) -> ParsedObservation:
        """Single-product shapes only; a catalogue page must use parse_all.

        `html` is the raw JSON text -- the parameter name is the
        SourceAdapter contract's, not a claim about the content type.
        """
        doc = self._load(html, url)
        if isinstance(doc.get("product"), dict):
            product = doc["product"]
        else:
            products = doc.get("products")
            if not isinstance(products, list) or not products:
                raise AdapterContractError(
                    f"{self.SOURCE}: {url} carries neither a product object "
                    "nor a non-empty products array"
                )
            if len(products) > 1:
                raise AdapterContractError(
                    f"{self.SOURCE}: {url} carries {len(products)} products; "
                    "parse() returns one observation and will not silently "
                    "drop the rest -- call parse_all()"
                )
            product = products[0]
        brand = self._resolve_brand(url)
        return self._parse_product(product, brand, url, observed_at, 0)

    # --- plumbing ----------------------------------------------------------

    def _load(self, payload: str | dict, url: str) -> dict:
        if isinstance(payload, dict):
            return payload
        text = (payload or "").strip()
        if not text:
            raise AdapterContractError(
                f"{self.SOURCE}: empty payload for {url}"
            )
        try:
            doc = json.loads(text)
        except ValueError as exc:
            # A storefront can answer HTML with a 200 in some configurations;
            # that must raise, never produce an empty row.
            raise AdapterContractError(
                f"{self.SOURCE}: {url} did not return JSON ({exc}); the first "
                f"80 bytes were {text[:80]!r}"
            ) from exc
        if not isinstance(doc, dict):
            raise AdapterContractError(
                f"{self.SOURCE}: {url} returned a {type(doc).__name__}, not an "
                "object"
            )
        return doc

    def _resolve_brand(self, url: str) -> LiveRetailBrand:
        if self.brand is not None:
            return self.brand
        host = re.sub(r"^[a-z]+://", "", url, flags=re.IGNORECASE).split("/")[0]
        host = host.split("@")[-1].split(":")[0]
        brand = brand_for_host(host)
        if brand is None:
            raise AdapterContractError(
                f"{self.SOURCE}: host {host!r} is not in the live-retail "
                "registry, so its brand name and — decisively — its currency "
                "are unknown. /products.json states no currency; guessing USD "
                "misreads DKK and EUR shops. Add the host to "
                "fmi.capture.brands.live_retail first."
            )
        if brand.currency is None:
            raise AdapterContractError(
                f"{self.SOURCE}: registry entry for {brand.name!r} has no "
                f"measured currency (status={brand.status}); refusing to "
                "assign prices to an unknown unit"
            )
        return brand

    # --- per product -------------------------------------------------------

    def _parse_product(
        self,
        product: Any,
        brand: LiveRetailBrand,
        endpoint_url: str,
        observed_at: datetime,
        position: int,
    ) -> ParsedObservation:
        if not isinstance(product, dict):
            raise AdapterContractError(
                f"{self.SOURCE}: {brand.name} product #{position} is a "
                f"{type(product).__name__}, not an object"
            )
        handle = str(product.get("handle") or "").strip()
        title = str(product.get("title") or "").strip()
        variants = product.get("variants")
        if not handle or not title or not isinstance(variants, list) or not variants:
            raise AdapterContractError(
                f"{self.SOURCE}: {brand.name} product #{position} is hollow "
                f"(handle={handle!r}, title={title!r}, "
                f"variants={len(variants) if isinstance(variants, list) else variants!r}); "
                "a product record without a handle, a title and at least one "
                "variant carries no price and no identity"
            )

        canonical_url = f"https://{brand.host}/products/{handle}"
        row = self.blank_intake_row(canonical_url, observed_at)
        qa_flags: list[str] = ["retail_live_reference"]
        # requested_url is the endpoint we actually fetched; final_url is the
        # resource this row describes. One fetch yields many rows, so these
        # genuinely differ here and collapsing them would lose the endpoint.
        row["requested_url"] = endpoint_url
        row["final_url"] = canonical_url

        row["brand"] = brand.name
        row["brand_raw"] = brand.name
        row["item_name"] = title
        row["listing_id"] = handle
        if product.get("id") not in (None, ""):
            row["product_id"] = str(product["id"])
        row["currency"] = brand.currency

        representative, price_flags = self._representative_variant(variants)
        qa_flags.extend(price_flags)
        if representative.get("id") not in (None, ""):
            row["variant_id"] = str(representative["id"])
        sku = representative.get("sku")
        if isinstance(sku, str) and sku.strip():
            row["sku_style_code"] = sku.strip()

        self._apply_prices(row, qa_flags, representative, brand)

        any_available = any(
            bool(v.get("available")) for v in variants if isinstance(v, dict)
        )
        row["status"] = (
            ListingStatus.ACTIVE.value
            if any_available
            else ListingStatus.UNAVAILABLE.value
        )

        self._apply_taxonomy(row, qa_flags, product)
        self._apply_options(row, representative, product)
        self._apply_times(row, product)

        facts = parse_body_html(product.get("body_html"))
        row["materials"] = facts.materials_text
        row["description"] = facts.marketing_text or None
        for flag in facts.flags:
            if flag not in qa_flags:
                qa_flags.append(flag)

        images = product.get("images")
        srcs = [
            img["src"]
            for img in images
            if isinstance(img, dict) and isinstance(img.get("src"), str)
        ] if isinstance(images, list) else []
        if srcs:
            row["image_urls"] = ", ".join(srcs)

        set_extras(
            row,
            price_reference_type="retail_live",
            available=bool(representative.get("available")),
            any_variant_available=any_available,
            variant_count=len(variants),
            available_variant_count=sum(
                1 for v in variants if isinstance(v, dict) and v.get("available")
            ),
            sku=row["sku_style_code"],
            published_at=product.get("published_at"),
            updated_at=product.get("updated_at"),
            created_at=product.get("created_at"),
            tags=product.get("tags") or None,
            # vendor is the mill/maker on several of these shops, which is
            # a manufacturing signal worth keeping and a brand key worth
            # refusing. See the module docstring.
            vendor_raw=product.get("vendor") or None,
            product_type_raw=product.get("product_type") or None,
            canonical_url=canonical_url,
            source_endpoint=endpoint_url,
            brand_host=brand.host,
            brand_tier_guess=brand.tier_guess,
            brand_department_focus=brand.department_focus,
            currency_source="live_retail registry /meta.json probe 2026-08-05",
            # manufacturing-vs-marketing inputs, kept structured and apart
            materials_structured=[
                {"percent": f.percent, "material": f.material, "raw": f.raw}
                for f in facts.materials
            ]
            or None,
            materials_percent_total=facts.materials_percent_total,
            made_in=facts.made_in,
            made_in_claims=facts.made_in_claims or None,
            fabric_origin_claims=facts.fabric_origin_claims or None,
            marketing_text=facts.marketing_text or None,
            body_text=facts.body_text or None,
            unmatched_percent_spans=facts.unmatched_percent_spans or None,
            refused_percent_ranges=facts.refused_percent_ranges or None,
            unmatched_origin_claims=facts.unmatched_origin_claims or None,
            # The shop's own record, verbatim as served, so a better parser
            # next year can re-read this capture without a refetch.
            source_record=product,
        )
        return self.finalize(row, qa_flags)

    @staticmethod
    def _representative_variant(
        variants: list[Any],
    ) -> tuple[dict, list[str]]:
        """The lowest-priced variant a shopper can actually buy today.

        Availability comes first and price second. The ask this corpus
        wants is the one a buyer can transact at right now, so an
        out-of-stock cheap size must not set the price -- ALD ships
        products where every variant is 198.00 and unavailable, and
        reporting that as a live ask would claim a purchasable price that
        does not exist. When nothing is in stock the lowest-priced variant
        is still used, and the row is flagged so the difference stays
        visible instead of being smoothed over.
        """
        parsed: list[tuple[Decimal, bool, dict]] = []
        for v in variants:
            if not isinstance(v, dict):
                continue
            amount = _decimal(v.get("price"))
            if amount is None:
                continue
            parsed.append((amount, bool(v.get("available")), v))
        if not parsed:
            raise AdapterContractError(
                "Shopify brand storefront: no variant carries a parseable "
                "price; a product row with no price is not an observation"
            )
        in_stock = [p for p in parsed if p[1]]
        if in_stock:
            return min(in_stock, key=lambda p: p[0])[2], []
        return min(parsed, key=lambda p: p[0])[2], ["no_variant_available"]

    def _apply_prices(
        self,
        row: dict[str, Any],
        qa_flags: list[str],
        variant: dict,
        brand: LiveRetailBrand,
    ) -> None:
        """asking_price is today's charge; original_price is the pre-markdown.

        See the module docstring for the five measured shapes of
        compare_at_price. Only compare_at > price is a markdown.
        """
        price = _decimal(variant.get("price"))
        if price is None:
            raise AdapterContractError(
                f"{self.SOURCE}: {brand.name} representative variant has no "
                "parseable price"
            )
        row["asking_price"] = _canonical(price)
        compare_raw = variant.get("compare_at_price")
        compare = _decimal(compare_raw)
        if compare is None:
            if compare_raw not in (None, ""):
                qa_flags.append("compare_at_price_unparseable")
                set_extras(row, compare_at_price_raw=compare_raw)
            return
        set_extras(row, compare_at_price_raw=str(compare_raw))
        if compare > price:
            row["original_price"] = _canonical(compare)
            qa_flags.append("retail_markdown_observed")
            set_extras(
                row,
                markdown_percent=float(
                    ((compare - price) / compare * 100).quantize(Decimal("0.01"))
                ),
            )
        elif compare == price:
            qa_flags.append("compare_at_equals_price")
        elif compare == 0:
            qa_flags.append("compare_at_zero_sentinel")
        else:
            qa_flags.append("compare_at_below_price")

    @staticmethod
    def _apply_taxonomy(
        row: dict[str, Any], qa_flags: list[str], product: dict
    ) -> None:
        tags = product.get("tags")
        tag_list = [t.strip() for t in tags if isinstance(t, str) and t.strip()] if isinstance(tags, list) else []
        product_type = str(product.get("product_type") or "").strip()

        facets: dict[str, list[str]] = {}
        for tag in tag_list:
            facet = RX_TAG_FACET.match(tag)
            if facet:
                facets.setdefault(facet.group(1).strip(), []).append(
                    facet.group(2).strip()
                )

        if product_type:
            row["category"] = product_type
        else:
            fallback = next(
                (v[0] for k, v in facets.items() if k.lower() == "category"), None
            )
            if fallback:
                row["category"] = fallback
                qa_flags.append("category_from_tag")

        for tag in tag_list:
            for pattern, department in _TAG_DEPARTMENT:
                if pattern.match(tag):
                    row["department"] = department
                    break
            if row["department"]:
                break

        seasons: list[str] = []
        for tag in tag_list:
            for match in RX_SEASON_CODE.finditer(tag):
                code = match.group(1).upper()
                if code not in seasons:
                    seasons.append(code)

        if tag_list:
            row["hashtags_style_tags"] = "; ".join(tag_list)
        set_extras(
            row,
            tag_facets=facets or None,
            season_codes=seasons or None,
            new_arrival=any(
                t.lower() in {"new arrivals", "new-arrivals", "new arrival", "new"}
                for t in tag_list
            )
            or None,
        )

    @staticmethod
    def _apply_options(
        row: dict[str, Any], variant: dict, product: dict
    ) -> None:
        options = product.get("options")
        if not isinstance(options, list):
            return
        for option in options:
            if not isinstance(option, dict):
                continue
            name = str(option.get("name") or "").strip().lower()
            position = option.get("position")
            key = f"option{position}" if isinstance(position, int) else None
            value = variant.get(key) if key else None
            if name in {"color", "colour"}:
                values = option.get("values")
                if isinstance(values, list) and values:
                    row["colors"] = "; ".join(str(v) for v in values)
                if isinstance(value, str) and value.strip():
                    set_extras(row, variant_color=value.strip())
            elif name == "size" and isinstance(value, str) and value.strip():
                row["size_label"] = value.strip()
                row["size_system"] = infer_size_system(value)
        set_extras(row, variant_title=variant.get("title") or None)

    @staticmethod
    def _apply_times(row: dict[str, Any], product: dict) -> None:
        """published_at is when the storefront listed it; updated_at is exact.

        Both are full ISO-8601 offsets straight from Shopify (verified
        2026-08-05: "2026-07-29T17:56:55-04:00"), so precision is exact,
        not relative. published_at is the new-arrival signal.

        The intake contract has listed_at_precision but no
        updated_at_precision column, so the updated timestamp's precision
        is stated in extras rather than invented as a row key -- writing
        an unlisted key is rejected outright by finalize().
        """
        published = product.get("published_at")
        if isinstance(published, str) and published.strip():
            row["listed_at_raw"] = published
            row["listed_at"] = published
            row["listed_at_precision"] = ListedAtPrecision.EXACT.value
        updated = product.get("updated_at")
        if isinstance(updated, str) and updated.strip():
            row["updated_at_raw"] = updated
            row["updated_at"] = updated
            set_extras(row, updated_at_precision=TimestampPrecision.EXACT.value)


def _decimal(raw: Any) -> Decimal | None:
    """Shopify prices are bare decimal strings; anything else is not a price."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    try:
        return Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, ArithmeticError):
        return None


def _canonical(amount: Decimal) -> str:
    text = format(amount, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"
