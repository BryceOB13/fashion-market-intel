"""Brand-direct live retail registry: the Shopify public storefront route.

    WHAT A SHOPIFY PUBLIC STOREFRONT ENDPOINT IS

Every Shopify-hosted shop serves its own catalogue back to its own
storefront as JSON at two unauthenticated paths:

    https://{host}/products.json?limit=250&page=N   -> the catalogue page
    https://{host}/products/{handle}.json           -> one product
    https://{host}/meta.json                        -> shop identity

These are the documents the shop's own theme and its search/filter
widgets read. They need no key, no token, no session and no cookie; they
are the same bytes any visitor's browser receives, served by Shopify's
own CDN as `application/json`. Reading them is in bounds for exactly that
reason: they are public, unauthenticated documents. The harvest sends one
self-identifying User-Agent and backs off when the host says to. A host
that does not answer with storefront JSON is recorded below with its probe
status and is not collected.

robots.txt is checked OUT OF BAND, not at fetch time: the collector has
no runtime robots fetch. The check is the audit recorded under ROBOTS below, and it is a standing
obligation on whoever edits the roster -- a host added here without its
robots.txt read is an unverified host. Stating it plainly beats implying
a runtime guard that does not exist.

    WHY THIS EXISTS AT ALL

The SSENSE-via-Wayback route is retired: archive-sourced retail is stale
by construction, and there is no automated origin route for ssense.com.
Brand-direct is live, is documented,
and happens to be a better product record.

    ROBOTS (read 2026-08-05)

Checked corridornyc.com, waxlondon.com, www.taylorstitch.com,
www.3sixteen.com, storymfg.com, www.alexmill.com, universalworks.co.uk
(302 -> universalworks.com) and www.aimeleondore.com. All eight answer
robots.txt with 200 and all eight carry Shopify's stock `User-agent: *`
group: `Allow: /` plus disallows scoped to /admin, /cart, /checkout(s),
/orders, /account, /services, /recommendations/products and a set of
faceted /collections query shapes. Nothing in any group disallows
/products.json, /products/*.json or /meta.json.

Verified 2026-08-05 (adversarial re-check, widened from that 8-host
sample to ALL 27 live hosts in the roster below, parsed with
urllib.robotparser against this module's exact User-Agent): 27/27 answer
robots.txt with HTTP 200, and can_fetch() is True for /products.json,
/meta.json and /products/*.json on every one of them. No host publishes a
Crawl-delay for our agent, so the collector's >=1s per-host floor is
stricter than anything any of these shops asks for. Re-run this audit
whenever a host is added -- the 8-host sample was not enough to justify
27 hosts of traffic.

    MEASURED 2026-08-05 -- THE PROBE THIS REGISTRY RECORDS

33 brands probed. 27 answer /products.json with 200 and current data; 6
do not, and the six are listed here with their real failure rather than
omitted. Every `currency` below was read from that host's own
/meta.json on 2026-08-05 -- it is measured, not inferred from the domain
suffix.

    THE CURRENCY TRAP THIS REGISTRY EXISTS TO CLOSE

`/products.json` contains NO currency field anywhere in the payload
(verified 2026-08-05: the strings "currency", "USD", "GBP" and "EUR"
each occur zero times in corridornyc.com's full response). Prices are
bare decimal strings in the shop's own default currency. A parser that
assumes USD gets Norse Projects wrong by a factor of six: its median
variant price of 1300 is DKK (~USD 190), not USD 1300. The earlier
survey line "Norse Projects 250/$1300" is exactly that mistake, and it
is corrected here. So: currency is a registry fact, sourced from
/meta.json, and ShopifyStorefrontAdapter refuses to parse a payload from
a host it cannot find a currency for rather than defaulting to USD.

    THROTTLING

Measured 2026-08-05: probing 33 hosts back-to-back at ~0.4s spacing drew
six transient 503s (Drake's, Oliver Spencer and Dehen 1920 on
/products.json; Universal Works, Folk and YMC on /meta.json). All six
returned 200 on a single retry at 4-6s spacing. 503 here means "slow
down", not "no route" -- a collector must back off and retry before it
records a host as having no route.

    TIER IS A GUESS, DEPARTMENT FOCUS IS A GUESS

`tier_guess` and `department_focus` are editorial judgments about where a
brand sits, not measurements, and they are named so they can never be
read as measured. Only `status`, `currency`, `probe_products_returned`
and `median_variant_price` came off the wire.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final


class ProbeStatus(StrEnum):
    """What the host actually did on 2026-08-05, verbatim.

    There is no "unknown" and no "pending": a brand is in this registry
    only because it was probed, and the probe either produced a 200 with
    products or produced a specific failure worth naming.
    """

    LIVE = "live"
    """200 on /products.json with a non-empty products array."""

    HTTP_403 = "http_403"
    """Host answered 403 on the storefront JSON paths. Not collected."""

    HTTP_404 = "http_404"
    """Path not found -- the shop is not on Shopify, or not at this host."""

    CONNECT_TIMEOUT = "connect_timeout"
    """TCP connect never completed within 20s."""

    DNS_ERROR = "dns_error"
    """Hostname does not resolve."""


@dataclass(frozen=True)
class LiveRetailBrand:
    """One brand's live-retail source of record.

    `host` is the host that answered, after redirects: universalworks.co.uk
    302s to universalworks.com and storymfg.com's meta reports
    www.storymfg.com, so the host stored here is the one to request.
    """

    name: str
    """Registry brand name. This -- never the payload's `vendor` field --
    is what lands in the intake row's brand column. Measured 2026-08-05:
    Corridor NYC's products carry vendor values of "CPI", "Innovative
    Knitwear", "Nanga", "Siena", "Alpafina", "Black Q" and "Original
    Madras Trading Co. (OMTC)"; Universal Works ships "Organic Handloom".
    On these shops `vendor` names the mill or maker, not the brand, which
    makes it a genuinely useful manufacturing signal and a disastrous
    brand key."""

    host: str
    """Host to request, after redirects. No scheme, no trailing slash."""

    currency: str | None
    """ISO code read from https://{host}/meta.json on 2026-08-05. None for
    non-responders. /products.json never states this itself."""

    tier_guess: str
    """Editorial guess: 'entry', 'mid', 'upper_mid' or 'luxury'. Not
    measured; do not compute against it without saying so."""

    department_focus: str
    """Editorial guess: 'mens', 'womens' or 'both'. Brand-level. The
    adapter never writes this into a row's department column -- a
    brand-level focus is not a per-product fact."""

    status: ProbeStatus
    probe_note: str
    """The measurement, in one line, dated. For non-responders this is the
    whole record: what failed and how."""

    probe_products_returned: int | None = None
    """Products returned by the 2026-08-05 full pull. 250 is the
    endpoint's page cap, not the catalogue size -- anything at 250 needs
    ?page=N pagination to be read in full."""

    median_variant_price: float | None = None
    """Median variant price from that same pull, in `currency`. Stored as
    a bare number precisely because it is meaningless without the
    currency field beside it."""


# The 27 responders, then the 6 non-responders. Ordering is deliberate:
# the failures are part of the registry, not an appendix to it.
LIVE_RETAIL_BRANDS: Final[tuple[LiveRetailBrand, ...]] = (
    LiveRetailBrand(
        name="Aime Leon Dore",
        host="www.aimeleondore.com",
        currency="USD",
        tier_guess="upper_mid",
        department_focus="both",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 250 products (page cap).",
        probe_products_returned=250,
        median_variant_price=148.0,
    ),
    LiveRetailBrand(
        name="Noah",
        host="noahny.com",
        currency="USD",
        tier_guess="mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 250 products (page cap).",
        probe_products_returned=250,
        median_variant_price=118.0,
    ),
    LiveRetailBrand(
        name="Corridor NYC",
        host="corridornyc.com",
        currency="USD",
        tier_guess="mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap)."
        ),
        probe_products_returned=250,
        median_variant_price=155.0,
    ),
    LiveRetailBrand(
        name="Wax London",
        host="waxlondon.com",
        currency="GBP",
        tier_guess="mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). "
            "Ships compare_at_price='0.00' as a not-marked-down sentinel."
        ),
        probe_products_returned=250,
        median_variant_price=93.0,
    ),
    LiveRetailBrand(
        name="Stussy",
        host="www.stussy.com",
        currency="USD",
        tier_guess="mid",
        department_focus="both",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 250 products (page cap).",
        probe_products_returned=250,
        median_variant_price=80.0,
    ),
    LiveRetailBrand(
        name="Story mfg",
        host="storymfg.com",
        currency="GBP",
        tier_guess="luxury",
        department_focus="both",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap); meta.json reports "
            "the canonical domain as www.storymfg.com. Ships at least one "
            "compare_at_price BELOW price (price 1395.00, compare_at "
            "315.16) -- incoherent as an original price."
        ),
        probe_products_returned=250,
        median_variant_price=255.0,
    ),
    LiveRetailBrand(
        name="Bode",
        host="bode.com",
        currency="USD",
        tier_guess="luxury",
        department_focus="both",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 250 products (page cap).",
        probe_products_returned=250,
        median_variant_price=720.0,
    ),
    LiveRetailBrand(
        name="Drakes",
        host="www.drakes.com",
        currency="GBP",
        tier_guess="luxury",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). Returned a transient "
            "503 under back-to-back probing and 200 on retry at 4s spacing."
        ),
        probe_products_returned=250,
        median_variant_price=275.0,
    ),
    LiveRetailBrand(
        name="18 East",
        host="18east.co",
        currency="USD",
        tier_guess="mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 250 products (page cap).",
        probe_products_returned=250,
        median_variant_price=188.0,
    ),
    LiveRetailBrand(
        name="Taylor Stitch",
        host="www.taylorstitch.com",
        currency="USD",
        tier_guess="mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). Body copy is often "
            "one bare title line with no composition and no origin."
        ),
        probe_products_returned=250,
        median_variant_price=128.0,
    ),
    LiveRetailBrand(
        name="Rowing Blazers",
        host="rowingblazers.com",
        currency="USD",
        tier_guess="upper_mid",
        department_focus="both",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 250 products (page cap).",
        probe_products_returned=250,
        median_variant_price=137.0,
    ),
    LiveRetailBrand(
        name="Percival",
        host="www.percivalclo.com",
        currency="GBP",
        tier_guess="mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 250 products (page cap).",
        probe_products_returned=250,
        median_variant_price=130.0,
    ),
    LiveRetailBrand(
        name="Universal Works",
        host="universalworks.com",
        currency="GBP",
        tier_guess="mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). universalworks.co.uk "
            "redirects here. meta.json 503'd under fast probing and gave "
            "200 (Nottingham, GB, GBP) on retry."
        ),
        probe_products_returned=250,
        median_variant_price=95.0,
    ),
    LiveRetailBrand(
        name="Oliver Spencer",
        host="oliverspencer.co.uk",
        currency="GBP",
        tier_guess="upper_mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). Transient 503 under "
            "back-to-back probing; 200 on retry at 4s spacing."
        ),
        probe_products_returned=250,
        median_variant_price=125.0,
    ),
    LiveRetailBrand(
        name="Folk",
        host="www.folkclothing.com",
        currency="GBP",
        tier_guess="upper_mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). meta.json 503'd "
            "under fast probing and gave 200 (London, GB, GBP) on retry."
        ),
        probe_products_returned=250,
        median_variant_price=135.0,
    ),
    LiveRetailBrand(
        name="YMC",
        host="www.youmustcreate.com",
        currency="GBP",
        tier_guess="mid",
        department_focus="both",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). meta.json needed two "
            "retries at 6s spacing before answering 200 (London, GB, GBP)."
        ),
        probe_products_returned=250,
        median_variant_price=200.0,
    ),
    LiveRetailBrand(
        name="Norse Projects",
        host="www.norseprojects.com",
        currency="DKK",
        tier_guess="mid",
        department_focus="both",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). meta.json currency "
            "is DKK with money_format '{{amount_with_comma_separator}} kr'. "
            "The median variant price of 1300 is DKK (~USD 190). Reading it "
            "as USD -- as the pre-registry survey line did -- overstates "
            "this brand by roughly 6x."
        ),
        probe_products_returned=250,
        median_variant_price=1300.0,
    ),
    LiveRetailBrand(
        name="Dehen 1920",
        host="dehen1920.com",
        currency="USD",
        tier_guess="upper_mid",
        department_focus="both",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). Transient 503 under "
            "back-to-back probing; 200 on retry at 4s spacing."
        ),
        probe_products_returned=250,
        median_variant_price=375.0,
    ),
    LiveRetailBrand(
        name="3sixteen",
        host="www.3sixteen.com",
        currency="USD",
        tier_guess="upper_mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). Body copy uses "
            "'!split! !details!' markers between prose and spec bullets."
        ),
        probe_products_returned=250,
        median_variant_price=240.0,
    ),
    LiveRetailBrand(
        name="Iron Heart",
        host="www.ironheart.co.uk",
        currency="GBP",
        tier_guess="upper_mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 250 products (page cap).",
        probe_products_returned=250,
        median_variant_price=307.0,
    ),
    LiveRetailBrand(
        name="Freenote Cloth",
        host="freenotecloth.com",
        currency="USD",
        tier_guess="upper_mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 250 products (page cap).",
        probe_products_returned=250,
        median_variant_price=305.0,
    ),
    LiveRetailBrand(
        name="Paloma Wool",
        host="palomawool.com",
        currency="EUR",
        tier_guess="upper_mid",
        department_focus="womens",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 250 products (page cap). meta.json currency "
            "EUR, money_format '{{amount_with_comma_separator}} €'."
        ),
        probe_products_returned=250,
        median_variant_price=175.0,
    ),
    LiveRetailBrand(
        name="Alex Mill",
        host="www.alexmill.com",
        currency="USD",
        tier_guess="mid",
        department_focus="both",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 249 products -- under the 250 page cap, so "
            "this is the whole catalogue. Ships compare_at_price EQUAL to "
            "price on undiscounted variants; that is a no-op badge, not a "
            "markdown."
        ),
        probe_products_returned=249,
        median_variant_price=175.0,
    ),
    LiveRetailBrand(
        name="Lisa Says Gah",
        host="lisasaysgah.com",
        currency="USD",
        tier_guess="mid",
        department_focus="womens",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 242 products -- whole catalogue.",
        probe_products_returned=242,
        median_variant_price=106.0,
    ),
    LiveRetailBrand(
        name="Left Field NYC",
        host="leftfieldnyc.com",
        currency="USD",
        tier_guess="mid",
        department_focus="mens",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 202 products -- whole catalogue.",
        probe_products_returned=202,
        median_variant_price=185.0,
    ),
    LiveRetailBrand(
        name="Nomasei",
        host="nomasei.com",
        currency="EUR",
        tier_guess="luxury",
        department_focus="womens",
        status=ProbeStatus.LIVE,
        probe_note="2026-08-05: 200, 138 products -- whole catalogue.",
        probe_products_returned=138,
        median_variant_price=430.0,
    ),
    LiveRetailBrand(
        name="Ginew",
        host="ginewusa.com",
        currency="USD",
        tier_guess="upper_mid",
        department_focus="both",
        status=ProbeStatus.LIVE,
        probe_note=(
            "2026-08-05: 200, 16 products -- whole catalogue, and small "
            "enough that a median over it is a weak statistic."
        ),
        probe_products_returned=16,
        median_variant_price=186.0,
    ),
    # --- hosts with no storefront JSON route. Recorded; not collected. ---
    LiveRetailBrand(
        name="Todd Snyder",
        host="www.toddsnyder.com",
        currency=None,
        tier_guess="upper_mid",
        department_focus="mens",
        status=ProbeStatus.HTTP_403,
        probe_note=(
            "2026-08-05: 403 on both /products.json and /meta.json. No "
            "storefront JSON route at this host; not collected."
        ),
    ),
    LiveRetailBrand(
        name="Buck Mason",
        host="www.buckmason.com",
        currency=None,
        tier_guess="mid",
        department_focus="both",
        status=ProbeStatus.HTTP_404,
        probe_note=(
            "2026-08-05: 404 on /products.json and /meta.json. The "
            "storefront is not Shopify-hosted at this host; not collected."
        ),
    ),
    LiveRetailBrand(
        name="Satta",
        host="satta.co",
        currency=None,
        tier_guess="mid",
        department_focus="both",
        status=ProbeStatus.HTTP_404,
        probe_note=(
            "2026-08-05: 404 on /products.json and /meta.json. Same reading "
            "as Buck Mason: not a Shopify storefront at this host."
        ),
    ),
    LiveRetailBrand(
        name="Wythe",
        host="wytheny.com",
        currency=None,
        tier_guess="mid",
        department_focus="both",
        status=ProbeStatus.CONNECT_TIMEOUT,
        probe_note=(
            "2026-08-05: TCP connect timed out at 20s on both paths. The "
            "host may simply have been down; worth re-probing before "
            "concluding anything."
        ),
    ),
    LiveRetailBrand(
        name="Kardo",
        host="kardostudio.com",
        currency=None,
        tier_guess="mid",
        department_focus="both",
        status=ProbeStatus.DNS_ERROR,
        probe_note=(
            "2026-08-05: DNS does not resolve ('nodename nor servname "
            "provided'). The host guess is wrong or the domain is gone; "
            "this needs a correct host before it needs a fetcher."
        ),
    ),
    LiveRetailBrand(
        name="Blluemsa",
        host="blluemsa.com",
        currency=None,
        tier_guess="mid",
        department_focus="womens",
        status=ProbeStatus.DNS_ERROR,
        probe_note=(
            "2026-08-05: DNS does not resolve. Same reading as Kardo -- an "
            "unverified host guess."
        ),
    ),
)


_BY_HOST: Final[dict[str, LiveRetailBrand]] = {
    brand.host.lower(): brand for brand in LIVE_RETAIL_BRANDS
}
_BY_NAME: Final[dict[str, LiveRetailBrand]] = {
    brand.name.lower(): brand for brand in LIVE_RETAIL_BRANDS
}


def brand_for_host(host: str) -> LiveRetailBrand | None:
    """Registry entry for a host, or None.

    A bare-vs-www mismatch is a spelling difference, not a different
    shop, so `corridornyc.com` and `www.corridornyc.com` both resolve.
    Nothing else is guessed: an unrecognised host returns None so the
    caller can refuse rather than invent a brand and a currency for it.
    """
    key = host.strip().lower().rstrip("/")
    if not key:
        return None
    hit = _BY_HOST.get(key)
    if hit is not None:
        return hit
    alt = key[4:] if key.startswith("www.") else f"www.{key}"
    return _BY_HOST.get(alt)


def brand_for_name(name: str) -> LiveRetailBrand | None:
    """Registry entry by exact registry name, case-insensitively."""
    return _BY_NAME.get(name.strip().lower())


def live_brands() -> tuple[LiveRetailBrand, ...]:
    """Only the brands whose endpoint actually answered on 2026-08-05."""
    return tuple(b for b in LIVE_RETAIL_BRANDS if b.status is ProbeStatus.LIVE)


def products_json_url(brand: LiveRetailBrand, page: int = 1, limit: int = 250) -> str:
    """The catalogue URL for one page.

    250 is the endpoint's hard page cap (measured 2026-08-05: every large
    catalogue truncates there), so a full read of any brand at the cap is
    a ?page=N walk, not a single request.
    """
    if page < 1:
        raise ValueError("page is 1-based")
    if not 1 <= limit <= 250:
        raise ValueError("limit must be 1..250; 250 is the endpoint cap")
    return f"https://{brand.host}/products.json?limit={limit}&page={page}"
