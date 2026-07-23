"""Coarse region normalization from displayed location text.

Implements resale_listings.region and country_code from the Unified Schema
sheet: the region is derived only from permitted coarse location text and
the country code is ISO 3166-1 alpha-2. City-level detail is dropped by
design (Source Mappings sheet: geocode only to the permitted coarse region;
minimize exact location). A city name may be used to infer the country, but
the normalized output never carries anything finer than region plus country.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

# Primary analysis regions plus rest-of-world buckets.
REGION_US = "US"
REGION_CA = "CA"
REGION_UK = "UK"
REGION_EU = "EU"
REGION_JP = "JP"
REGION_KR = "KR"
REGION_AU = "AU"
REGION_OTHER_EUROPE = "other_europe"
REGION_OTHER_AMERICAS = "other_americas"
REGION_OTHER_ASIA_PACIFIC = "other_asia_pacific"
REGION_MIDDLE_EAST_AFRICA = "middle_east_africa"
REGION_UNKNOWN = "unknown"

ALL_REGIONS = frozenset(
    {
        REGION_US,
        REGION_CA,
        REGION_UK,
        REGION_EU,
        REGION_JP,
        REGION_KR,
        REGION_AU,
        REGION_OTHER_EUROPE,
        REGION_OTHER_AMERICAS,
        REGION_OTHER_ASIA_PACIFIC,
        REGION_MIDDLE_EAST_AFRICA,
        REGION_UNKNOWN,
    }
)

EU_MEMBERS = frozenset(
    """
    AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK
    SI ES SE
    """.split()
)

_OTHER_EUROPE = frozenset(
    "CH NO IS LI MC AD SM VA GI UA RS BA ME MK AL MD BY RU TR GE AM AZ".split()
)
_OTHER_AMERICAS = frozenset(
    "MX BR AR CL CO PE UY PY BO EC VE CR PA GT DO JM CU HT HN NI SV BS BB TT".split()
)
_OTHER_ASIA_PACIFIC = frozenset(
    "CN HK TW SG TH VN MY PH ID IN PK BD LK NP MM KH LA MN NZ FJ BN MO KZ UZ".split()
)
_MIDDLE_EAST_AFRICA = frozenset(
    """
    AE SA QA KW BH OM IL JO LB IQ IR YE EG MA DZ TN LY ZA NG KE GH ET TZ UG
    SN CI CM ZW ZM BW NA MU MZ AO SD
    """.split()
)

_KNOWN_COUNTRIES = (
    frozenset({"US", "CA", "GB", "JP", "KR", "AU"})
    | EU_MEMBERS
    | _OTHER_EUROPE
    | _OTHER_AMERICAS
    | _OTHER_ASIA_PACIFIC
    | _MIDDLE_EAST_AFRICA
)

# Folded country name variants to ISO 3166-1 alpha-2.
COUNTRY_ALIASES: dict[str, str] = {
    "united states": "US",
    "united states of america": "US",
    "usa": "US",
    "america": "US",
    "canada": "CA",
    "united kingdom": "GB",
    "uk": "GB",
    "great britain": "GB",
    "britain": "GB",
    "england": "GB",
    "scotland": "GB",
    "wales": "GB",
    "northern ireland": "GB",
    "japan": "JP",
    "south korea": "KR",
    "korea": "KR",
    "republic of korea": "KR",
    "australia": "AU",
    "france": "FR",
    "germany": "DE",
    "deutschland": "DE",
    "italy": "IT",
    "italia": "IT",
    "spain": "ES",
    "espana": "ES",
    "portugal": "PT",
    "netherlands": "NL",
    "holland": "NL",
    "belgium": "BE",
    "austria": "AT",
    "ireland": "IE",
    "sweden": "SE",
    "denmark": "DK",
    "finland": "FI",
    "poland": "PL",
    "greece": "GR",
    "czech republic": "CZ",
    "czechia": "CZ",
    "romania": "RO",
    "hungary": "HU",
    "bulgaria": "BG",
    "croatia": "HR",
    "slovakia": "SK",
    "slovenia": "SI",
    "lithuania": "LT",
    "latvia": "LV",
    "estonia": "EE",
    "luxembourg": "LU",
    "malta": "MT",
    "cyprus": "CY",
    "switzerland": "CH",
    "norway": "NO",
    "iceland": "IS",
    "ukraine": "UA",
    "serbia": "RS",
    "turkey": "TR",
    "turkiye": "TR",
    "russia": "RU",
    "russian federation": "RU",
    "mexico": "MX",
    "brazil": "BR",
    "brasil": "BR",
    "argentina": "AR",
    "chile": "CL",
    "colombia": "CO",
    "peru": "PE",
    "china": "CN",
    "hong kong": "HK",
    "taiwan": "TW",
    "singapore": "SG",
    "thailand": "TH",
    "vietnam": "VN",
    "viet nam": "VN",
    "malaysia": "MY",
    "philippines": "PH",
    "indonesia": "ID",
    "india": "IN",
    "new zealand": "NZ",
    "united arab emirates": "AE",
    "uae": "AE",
    "saudi arabia": "SA",
    "israel": "IL",
    "south africa": "ZA",
    "nigeria": "NG",
    "egypt": "EG",
    "morocco": "MA",
    "kenya": "KE",
}

_US_STATE_NAMES = frozenset(
    """
    alabama alaska arizona arkansas california colorado connecticut delaware
    florida georgia hawaii idaho illinois indiana iowa kansas kentucky
    louisiana maine maryland massachusetts michigan minnesota mississippi
    missouri montana nebraska nevada ohio oklahoma oregon pennsylvania
    tennessee texas utah vermont virginia washington wisconsin wyoming
    """.split()
    + [
        "new hampshire",
        "new jersey",
        "new mexico",
        "new york",
        "north carolina",
        "north dakota",
        "rhode island",
        "south carolina",
        "south dakota",
        "west virginia",
        "district of columbia",
        "puerto rico",
    ]
)

_US_STATE_ABBREVS = frozenset(
    """
    al ak az ar ca co ct de fl ga hi id il in ia ks ky la me md ma mi mn ms
    mo mt ne nv nh nj nm ny nc nd oh ok or pa ri sc sd tn tx ut vt va wa wv
    wi wy dc pr
    """.split()
)

# NL is omitted on purpose: it collides with the Netherlands.
_CA_PROVINCE_ABBREVS = frozenset("on qc bc ab mb sk ns nb pe yt nt nu".split())

CITY_TO_COUNTRY: dict[str, str] = {
    "new york": "US",
    "nyc": "US",
    "brooklyn": "US",
    "los angeles": "US",
    "san francisco": "US",
    "chicago": "US",
    "miami": "US",
    "seattle": "US",
    "boston": "US",
    "atlanta": "US",
    "dallas": "US",
    "houston": "US",
    "portland": "US",
    "london": "GB",
    "manchester": "GB",
    "paris": "FR",
    "lyon": "FR",
    "marseille": "FR",
    "berlin": "DE",
    "munich": "DE",
    "hamburg": "DE",
    "cologne": "DE",
    "milan": "IT",
    "milano": "IT",
    "rome": "IT",
    "roma": "IT",
    "florence": "IT",
    "madrid": "ES",
    "barcelona": "ES",
    "amsterdam": "NL",
    "rotterdam": "NL",
    "brussels": "BE",
    "antwerp": "BE",
    "vienna": "AT",
    "stockholm": "SE",
    "copenhagen": "DK",
    "oslo": "NO",
    "zurich": "CH",
    "geneva": "CH",
    "lisbon": "PT",
    "dublin": "IE",
    "warsaw": "PL",
    "tokyo": "JP",
    "osaka": "JP",
    "kyoto": "JP",
    "nagoya": "JP",
    "fukuoka": "JP",
    "seoul": "KR",
    "busan": "KR",
    "toronto": "CA",
    "vancouver": "CA",
    "montreal": "CA",
    "calgary": "CA",
    "ottawa": "CA",
    "sydney": "AU",
    "melbourne": "AU",
    "brisbane": "AU",
    "perth": "AU",
    "auckland": "NZ",
    "shanghai": "CN",
    "beijing": "CN",
    "dubai": "AE",
    "moscow": "RU",
    "mexico city": "MX",
    "sao paulo": "BR",
    "rio de janeiro": "BR",
    "buenos aires": "AR",
}


@dataclass(frozen=True)
class RegionResult:
    """Coarse region plus ISO country; never finer than that by design."""

    region: str
    country_code: str | None
    location_raw: str | None


def region_for_country(country_code: str | None) -> str:
    """Map an ISO 3166-1 alpha-2 code to the coarse analysis region."""
    if country_code is None:
        return REGION_UNKNOWN
    code = country_code.strip().upper()
    if code == "US":
        return REGION_US
    if code == "CA":
        return REGION_CA
    if code == "GB":
        return REGION_UK
    if code == "JP":
        return REGION_JP
    if code == "KR":
        return REGION_KR
    if code == "AU":
        return REGION_AU
    if code in EU_MEMBERS:
        return REGION_EU
    if code in _OTHER_EUROPE:
        return REGION_OTHER_EUROPE
    if code in _OTHER_AMERICAS:
        return REGION_OTHER_AMERICAS
    if code in _OTHER_ASIA_PACIFIC:
        return REGION_OTHER_ASIA_PACIFIC
    if code in _MIDDLE_EAST_AFRICA:
        return REGION_MIDDLE_EAST_AFRICA
    return REGION_UNKNOWN


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    folded = re.sub(r"[^a-z0-9,]+", " ", stripped.casefold())
    return re.sub(r"\s+", " ", folded).strip()


def _resolve_part(part: str) -> str | None:
    """Resolve one comma-separated location part to a country code.

    Lookup order for two-letter tokens: US state, Canadian province, then
    ISO country code. This favors the "City, ST" convention common on the
    in-scope marketplaces and is a documented tradeoff of this mapping.
    """
    part = part.strip()
    if not part:
        return None
    if part in COUNTRY_ALIASES:
        return COUNTRY_ALIASES[part]
    if part in _US_STATE_NAMES:
        return "US"
    if len(part) == 2:
        if part in _US_STATE_ABBREVS:
            return "US"
        if part in _CA_PROVINCE_ABBREVS:
            return "CA"
        upper = part.upper()
        if upper in _KNOWN_COUNTRIES:
            return upper
        return None
    if part in CITY_TO_COUNTRY:
        return CITY_TO_COUNTRY[part]
    return None


def _phrase_scan(folded: str, table: dict[str, str]) -> str | None:
    """Find a known phrase inside free-form text on word boundaries."""
    padded = f" {folded.replace(',', ' ')} "
    for phrase, code in table.items():
        if f" {phrase} " in padded:
            return code
    return None


def normalize_region(location_text: str | None) -> RegionResult:
    """Normalize displayed location text to region plus ISO country code.

    Output is coarse only: city-level detail is used at most to infer the
    country and is never carried into the normalized fields. Unrecognized
    text stays unknown.
    """
    if location_text is None or not str(location_text).strip():
        return RegionResult(REGION_UNKNOWN, None, location_text)

    folded = _fold(str(location_text))
    if not folded:
        return RegionResult(REGION_UNKNOWN, None, location_text)

    # Location strings usually end with the country or state, so parts are
    # resolved right to left.
    for part in reversed(folded.split(",")):
        code = _resolve_part(part)
        if code is not None:
            return RegionResult(region_for_country(code), code, location_text)

    # Fall back to scanning the whole string for known country or city
    # phrases, for free-form text such as "shipped from japan".
    code = _phrase_scan(folded, COUNTRY_ALIASES)
    if code is None:
        code = _phrase_scan(folded, CITY_TO_COUNTRY)
    if code is not None:
        return RegionResult(region_for_country(code), code, location_text)

    if "europe" in folded:
        return RegionResult(REGION_EU, None, location_text)

    return RegionResult(REGION_UNKNOWN, None, location_text)
