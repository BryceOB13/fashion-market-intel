from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from bs4 import BeautifulSoup, Tag

from .url import listing_id_from_url

SourceType = Literal["url", "json_ld", "metadata", "visible_dom", "derived"]
Status = Literal["active", "sold", "unknown"]


@dataclass(frozen=True)
class Candidate:
    value: Any
    source_type: SourceType
    source_path: str
    confidence: float
    raw_value: Any = None


@dataclass(frozen=True)
class JsonLdEntry:
    value: dict[str, Any]
    script_index: int
    json_path: str


def _normalize(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\xa0", " ")).strip()


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in map(_normalize, values) if value))


def _direct_text(tag: Tag) -> str:
    return _normalize(" ".join(str(node) for node in tag.find_all(string=True, recursive=False)))


def _css_path(tag: Tag) -> str:
    parts: list[str] = []
    current: Tag | None = tag

    while (
        current
        and current.name
        and current.name != "[document]"
        and len(parts) < 6
    ):
        element_id = current.get("id")
        if element_id:
            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(element_id))
            parts.insert(0, f"{current.name}#{safe_id}")
            break

        test_id = current.get("data-testid")
        if test_id:
            escaped = str(test_id).replace('"', '\\"')
            parts.insert(0, f'{current.name}[data-testid="{escaped}"]')
            break

        suffix = ""
        parent = current.parent if isinstance(current.parent, Tag) else None
        if parent:
            siblings = [
                child
                for child in parent.children
                if isinstance(child, Tag) and child.name == current.name
            ]
            if len(siblings) > 1:
                suffix = f":nth-of-type({siblings.index(current) + 1})"

        parts.insert(0, f"{current.name}{suffix}")
        current = parent

    return " > ".join(parts)


def _find_labeled_value(soup: BeautifulSoup, labels: list[str]) -> Candidate | None:
    label_map = {label.lower(): label for label in labels}
    for tag in soup.find_all(["dt", "th", "label", "span", "p", "div"]):
        own_text = _direct_text(tag).removesuffix(":")
        if own_text.lower() not in label_map:
            continue

        sibling = tag.find_next_sibling()
        if isinstance(sibling, Tag):
            value = _normalize(sibling.get_text(" ", strip=True))
            if value and value.lower() != own_text.lower():
                return Candidate(
                    value,
                    "visible_dom",
                    f"{_css_path(tag)} + {sibling.name}",
                    0.86,
                    value,
                )

        parent = tag.parent if isinstance(tag.parent, Tag) else None
        if parent:
            full = _normalize(parent.get_text(" ", strip=True))
            value = _normalize(re.sub(rf"^{re.escape(own_text)}\s*:?\s*", "", full, flags=re.I))
            if value and value.lower() != full.lower():
                return Candidate(value, "visible_dom", _css_path(parent), 0.82, value)
    return None


def _parse_json_ld(soup: BeautifulSoup, warnings: list[str]) -> list[JsonLdEntry]:
    entries: list[JsonLdEntry] = []

    def walk(value: Any, script_index: int, path: str) -> None:
        if isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, script_index, f"{path}[{index}]")
            return
        if not isinstance(value, dict):
            return

        entries.append(JsonLdEntry(value, script_index, path))
        graph = value.get("@graph")
        if isinstance(graph, list):
            for index, item in enumerate(graph):
                walk(item, script_index, f'{path}["@graph"][{index}]')

    for script_index, script in enumerate(soup.select('script[type="application/ld+json"]')):
        try:
            parsed = json.loads(script.string or script.get_text())
        except (TypeError, json.JSONDecodeError):
            warnings.append(f"Skipped invalid JSON-LD script at index {script_index}.")
            continue
        walk(parsed, script_index, "$")

    return entries


def _type_includes(record: dict[str, Any], expected: str) -> bool:
    raw = record.get("@type")
    values = raw if isinstance(raw, list) else [raw]
    return any(_normalize(value).lower() == expected.lower() for value in values)


def _json_candidate(
    entry: JsonLdEntry,
    suffix: str,
    value: Any,
    confidence: float = 0.95,
    *,
    raw_value: Any = None,
) -> Candidate:
    path = (
        f'script[type="application/ld+json"]:eq({entry.script_index})'
        f"{entry.json_path}{suffix}"
    )
    return Candidate(
        value,
        "json_ld",
        path,
        confidence,
        value if raw_value is None else raw_value,
    )


def _string_value(value: Any) -> str | None:
    result = _normalize(value)
    return result or None


def _string_array(value: Any) -> list[str]:
    if isinstance(value, list):
        return _unique([item for value_item in value for item in _string_array(value_item)])
    if isinstance(value, dict):
        return _string_array(value.get("name") or value.get("url"))
    text = _string_value(value)
    return [text] if text else []


def _parse_money(raw: Any, currency_hint: Any = None) -> dict[str, str | None] | None:
    text = _normalize(raw)
    if not text:
        return None

    match = re.search(
        r"(?:(USD|US\$|CAD|C\$|GBP|EUR|AUD|JPY|\$|£|€)\s*)?"
        r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
        text,
        re.I,
    )
    if not match:
        return None

    token = (match.group(1) or "").upper()
    hint = _normalize(currency_hint).upper() or None
    symbol_currency: dict[str, str | None] = {
        "USD": "USD",
        "US$": "USD",
        "CAD": "CAD",
        "C$": "CAD",
        "GBP": "GBP",
        "EUR": "EUR",
        "AUD": "AUD",
        "JPY": "JPY",
        "$": hint,
        "£": "GBP",
        "€": "EUR",
    }
    return {
        "amount": match.group(2).replace(",", ""),
        "currency": hint or symbol_currency.get(token),
        "raw": text,
    }


def _condition_label(raw: Any) -> str | None:
    value = _normalize(raw)
    if not value:
        return None
    tail = value.rsplit("/", 1)[-1]
    return _normalize(re.sub(r"Condition$", "", tail, flags=re.I)) or value


def _availability_status(raw: Any) -> Status:
    value = _normalize(raw).lower()
    if re.search(r"instock|limitedavailability|preorder|onlineonly", value):
        return "active"
    if re.search(r"outofstock|discontinued|soldout", value):
        return "sold"
    return "unknown"


def _parse_percent(raw: Any) -> int | float | None:
    match = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", _normalize(raw))
    if not match:
        return None
    value = float(match.group(1))
    if not 0 <= value <= 100:
        return None
    return int(value) if value.is_integer() else value


def _meta_candidate(
    soup: BeautifulSoup, selectors: list[str], confidence: float = 0.88
) -> Candidate | None:
    for selector in selectors:
        tag = soup.select_one(selector)
        if not isinstance(tag, Tag):
            continue
        value = _normalize(tag.get("content") or tag.get("href"))
        if value:
            return Candidate(value, "metadata", selector, confidence, value)
    return None


def _text_match_candidate(
    body_text: str,
    pattern: str,
    field_label: str,
    confidence: float = 0.7,
) -> Candidate | None:
    match = re.search(pattern, body_text, re.I)
    if not match:
        return None
    value = _normalize(match.group(1))
    if not value:
        return None
    return Candidate(
        value,
        "visible_dom",
        f"body text regex: {field_label}",
        confidence,
        match.group(0),
    )


def _record(
    provenance: list[dict[str, Any]], field: str, candidate: Candidate | None
) -> Any:
    if candidate is None:
        return None
    row = {
        "field": field,
        "source_type": candidate.source_type,
        "source_path": candidate.source_path,
        "confidence": candidate.confidence,
    }
    if candidate.raw_value is not None:
        row["raw_value"] = candidate.raw_value
    provenance.append(row)
    return candidate.value


def _collect_images(
    soup: BeautifulSoup, title: str | None, structured_urls: list[str]
) -> list[dict[str, Any]]:
    candidates: list[tuple[int, str, str | None]] = []
    structured_order = {url: index for index, url in enumerate(structured_urls)}

    for dom_index, tag in enumerate(soup.select("main img, article img")):
        src = _normalize(tag.get("src") or tag.get("data-src") or tag.get("data-lazy-src"))
        if not re.match(r"^https?://", src, re.I) or re.search(r"\.svg(?:\?|$)", src, re.I):
            continue

        try:
            width = int(tag.get("width") or 0)
            height = int(tag.get("height") or 0)
        except (TypeError, ValueError):
            width = height = 0
        if (0 < width < 100) or (0 < height < 100):
            continue

        alt = _normalize(tag.get("alt")) or None
        structured = src in structured_order
        title_related = bool(title and alt and alt.lower() in title.lower())
        if not structured and not alt and not title_related:
            continue
        priority = structured_order.get(src, 1000 + dom_index)
        candidates.append((priority, src, alt))

    for index, url in enumerate(structured_urls):
        if not any(candidate[1] == url for candidate in candidates):
            candidates.append((index, url, None))

    images: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _, url, alt in sorted(candidates):
        if url in seen:
            continue
        seen.add(url)
        images.append({"position": len(images) + 1, "url": url, "alt": alt})
    return images


def _empty_data() -> dict[str, Any]:
    return {
        "listing_id": None,
        "canonical_url": None,
        "status": "unknown",
        "brands": [],
        "title": None,
        "department": None,
        "size": {"displayed": None, "equivalents": []},
        "condition": None,
        "seller_region": None,
        "pricing": {
            "asking_price": None,
            "original_price": None,
            "sold_price": None,
            "discount_percent": None,
        },
        "shipping": {"price": None, "origin": None, "destinations": []},
        "description": None,
        "images": [],
        "color": None,
        "market_tags": [],
        "verification_status": None,
        "posted_relative": None,
        "bumped_relative": None,
        "breadcrumbs": [],
    }


def extract_listing(
    html: str,
    *,
    input_mode: Literal["selenium", "saved_html"],
    source_url: str | None = None,
    extracted_at: str | None = None,
) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    warnings: list[str] = []
    provenance: list[dict[str, Any]] = []
    data = _empty_data()
    page_title = _normalize(soup.title.get_text()) if soup.title else None

    body_copy = BeautifulSoup(str(soup.body or soup), "html.parser")
    for tag in body_copy.select("script, style, noscript"):
        tag.decompose()
    body_text = _normalize(body_copy.get_text(" ", strip=True))

    entries = _parse_json_ld(soup, warnings)
    product = next((entry for entry in entries if _type_includes(entry.value, "Product")), None)
    breadcrumb_list = next(
        (entry for entry in entries if _type_includes(entry.value, "BreadcrumbList")),
        None,
    )

    canonical = _meta_candidate(soup, ['link[rel="canonical"]'], 0.99)
    if canonical is None and product and _string_value(product.value.get("url")):
        canonical = _json_candidate(product, ".url", _normalize(product.value["url"]), 0.96)
    if canonical is None and source_url:
        canonical = Candidate(source_url, "url", "CLI --url", 0.98, source_url)
    data["canonical_url"] = _record(provenance, "canonical_url", canonical)

    listing_id = (
        listing_id_from_url(data["canonical_url"])
        or listing_id_from_url(source_url)
        or (_string_value(product.value.get("productID") or product.value.get("sku")) if product else None)
    )
    if listing_id:
        from_url = listing_id_from_url(data["canonical_url"]) or listing_id_from_url(source_url)
        data["listing_id"] = _record(
            provenance,
            "listing_id",
            Candidate(
                listing_id,
                "url" if from_url else "json_ld",
                "canonical URL pathname" if from_url else f"{product.json_path}.productID",
                0.99 if from_url else 0.93,
                listing_id,
            ),
        )

    explicit_sold: Tag | None = None
    for tag in soup.select('[data-testid*="sold" i], [class*="sold" i]'):
        if re.search(r"\bsold\b", _normalize(tag.get_text(" ", strip=True)), re.I):
            explicit_sold = tag
            break

    status_candidate: Candidate | None = None
    if explicit_sold:
        status_candidate = Candidate(
            "sold",
            "visible_dom",
            _css_path(explicit_sold),
            0.96,
            _normalize(explicit_sold.get_text(" ", strip=True)),
        )
    else:
        sold_match = re.search(
            r"\bSold(?:\s+for\s+(?:USD|US\$|\$|£|€)?\s*[\d,]+)?\b",
            body_text,
            re.I,
        )
        if sold_match:
            status_candidate = Candidate(
                "sold", "visible_dom", "body text: explicit Sold state", 0.88, sold_match.group(0)
            )
        elif product:
            offers = product.value.get("offers")
            offer = offers[0] if isinstance(offers, list) and offers else offers
            if isinstance(offer, dict):
                status = _availability_status(offer.get("availability"))
                if status != "unknown":
                    status_candidate = _json_candidate(
                        product,
                        ".offers.availability",
                        status,
                        0.9 if status == "active" else 0.78,
                        raw_value=offer.get("availability"),
                    )
    data["status"] = _record(provenance, "status", status_candidate) or "unknown"

    product_name = _string_value(product.value.get("name")) if product else None
    heading = soup.select_one("main h1, article h1, h1")
    if product and product_name:
        title_candidate = _json_candidate(product, ".name", product_name)
    elif isinstance(heading, Tag) and _normalize(heading.get_text(" ", strip=True)):
        title = _normalize(heading.get_text(" ", strip=True))
        title_candidate = Candidate(title, "visible_dom", _css_path(heading), 0.9, title)
    else:
        title_candidate = _meta_candidate(soup, ['meta[property="og:title"]'], 0.82)
    data["title"] = _record(provenance, "title", title_candidate)

    brands_candidate: Candidate | None = None
    if product:
        brands = [
            part
            for brand in _string_array(product.value.get("brand"))
            for part in re.split(r"\s*×\s*", brand)
        ]
        if brands:
            brands_candidate = _json_candidate(product, ".brand", _unique(brands))
    if brands_candidate is None:
        labeled = _find_labeled_value(soup, ["Designer", "Designers", "Brand", "Brands"])
        if labeled:
            brands_candidate = Candidate(
                _unique(re.split(r"\s*×\s*", labeled.value)),
                labeled.source_type,
                labeled.source_path,
                labeled.confidence,
                labeled.raw_value,
            )
    data["brands"] = _record(provenance, "brands", brands_candidate) or []

    data["department"] = _record(
        provenance, "department", _find_labeled_value(soup, ["Department"])
    )
    size = _find_labeled_value(soup, ["Size"])
    data["size"]["displayed"] = _record(provenance, "size.displayed", size)
    equivalents = _find_labeled_value(
        soup, ["Equivalent Size", "Equivalent Sizes", "Size Equivalents"]
    )
    if equivalents:
        candidate = Candidate(
            _unique(re.split(r"\s*(?:/|,|·|\|)\s*", equivalents.value)),
            equivalents.source_type,
            equivalents.source_path,
            equivalents.confidence,
            equivalents.raw_value,
        )
        data["size"]["equivalents"] = _record(provenance, "size.equivalents", candidate) or []

    condition_from_json = _condition_label(product.value.get("itemCondition")) if product else None
    condition_candidate = (
        _json_candidate(product, ".itemCondition", condition_from_json)
        if product and condition_from_json
        else _find_labeled_value(soup, ["Condition"])
    )
    data["condition"] = _record(provenance, "condition", condition_candidate)
    data["seller_region"] = _record(
        provenance,
        "seller_region",
        _find_labeled_value(soup, ["Seller Region", "Seller Location", "Location"]),
    )

    primary_offer: Candidate | None = None
    if product:
        offers = product.value.get("offers")
        offer = offers[0] if isinstance(offers, list) and offers else offers
        if isinstance(offer, dict):
            money = _parse_money(offer.get("price"), offer.get("priceCurrency"))
            if money:
                primary_offer = _json_candidate(
                    product, ".offers.price", money, raw_value=offer.get("price")
                )
    if primary_offer is None:
        amount = _meta_candidate(
            soup,
            ['meta[property="product:price:amount"]', 'meta[property="og:price:amount"]'],
            0.9,
        )
        currency = _meta_candidate(
            soup,
            ['meta[property="product:price:currency"]', 'meta[property="og:price:currency"]'],
            0.9,
        )
        money = _parse_money(amount.value, currency.value if currency else None) if amount else None
        if amount and money:
            primary_offer = Candidate(
                money, amount.source_type, amount.source_path, amount.confidence, amount.raw_value
            )

    sold_label = _find_labeled_value(soup, ["Sold Price", "Sold For"])
    asking_label = _find_labeled_value(soup, ["Price", "Asking Price"])
    sold_money = _parse_money(sold_label.value) if sold_label else None
    asking_money = _parse_money(asking_label.value) if asking_label else None
    if sold_label and sold_money:
        data["pricing"]["sold_price"] = _record(
            provenance,
            "pricing.sold_price",
            Candidate(
                sold_money,
                sold_label.source_type,
                sold_label.source_path,
                sold_label.confidence,
                sold_label.raw_value,
            ),
        )
    elif data["status"] == "sold" and primary_offer:
        data["pricing"]["sold_price"] = _record(
            provenance, "pricing.sold_price", primary_offer
        )

    if asking_label and asking_money and data["status"] != "sold":
        data["pricing"]["asking_price"] = _record(
            provenance,
            "pricing.asking_price",
            Candidate(
                asking_money,
                asking_label.source_type,
                asking_label.source_path,
                asking_label.confidence,
                asking_label.raw_value,
            ),
        )
    elif data["status"] != "sold" and primary_offer:
        data["pricing"]["asking_price"] = _record(
            provenance, "pricing.asking_price", primary_offer
        )

    original_label = _find_labeled_value(soup, ["Original Price", "Previous Price"])
    original_money = _parse_money(original_label.value) if original_label else None
    if original_label and original_money:
        data["pricing"]["original_price"] = _record(
            provenance,
            "pricing.original_price",
            Candidate(
                original_money,
                original_label.source_type,
                original_label.source_path,
                original_label.confidence,
                original_label.raw_value,
            ),
        )

    discount_label = _find_labeled_value(soup, ["Discount", "Price Drop"])
    discount = _parse_percent(discount_label.value) if discount_label else None
    if discount_label and discount is not None:
        data["pricing"]["discount_percent"] = _record(
            provenance,
            "pricing.discount_percent",
            Candidate(
                discount,
                discount_label.source_type,
                discount_label.source_path,
                discount_label.confidence,
                discount_label.raw_value,
            ),
        )
    elif data["pricing"]["original_price"] and data["pricing"]["asking_price"]:
        original = float(data["pricing"]["original_price"]["amount"])
        asking = float(data["pricing"]["asking_price"]["amount"])
        calculated = round((original - asking) / original * 100) if original > 0 else -1
        if 0 <= calculated <= 100:
            data["pricing"]["discount_percent"] = _record(
                provenance,
                "pricing.discount_percent",
                Candidate(
                    calculated,
                    "derived",
                    "(original_price - asking_price) / original_price",
                    0.82,
                    {"original": original, "asking": asking},
                ),
            )

    shipping_label = _find_labeled_value(soup, ["Shipping", "Shipping Price"])
    shipping_money = _parse_money(shipping_label.value) if shipping_label else None
    if shipping_label and shipping_money:
        data["shipping"]["price"] = _record(
            provenance,
            "shipping.price",
            Candidate(
                shipping_money,
                shipping_label.source_type,
                shipping_label.source_path,
                shipping_label.confidence,
                shipping_label.raw_value,
            ),
        )
    data["shipping"]["origin"] = _record(
        provenance,
        "shipping.origin",
        _find_labeled_value(soup, ["Ships From", "Shipping Origin"]),
    )
    destination_label = _find_labeled_value(
        soup, ["Ships To", "Shipping Destinations"]
    )
    if destination_label:
        destination_candidate = Candidate(
            _unique(re.split(r"\s*(?:,|·|\|)\s*", destination_label.value)),
            destination_label.source_type,
            destination_label.source_path,
            destination_label.confidence,
            destination_label.raw_value,
        )
        data["shipping"]["destinations"] = (
            _record(provenance, "shipping.destinations", destination_candidate) or []
        )

    description_from_json = _string_value(product.value.get("description")) if product else None
    description_candidate = (
        _json_candidate(product, ".description", description_from_json)
        if product and description_from_json
        else _find_labeled_value(soup, ["Description", "Seller Description"])
    )
    data["description"] = _record(provenance, "description", description_candidate)

    color_from_json = _string_value(product.value.get("color")) if product else None
    color_candidate = (
        _json_candidate(product, ".color", color_from_json)
        if product and color_from_json
        else _find_labeled_value(soup, ["Color", "Colour"])
    )
    data["color"] = _record(provenance, "color", color_candidate)

    market = _find_labeled_value(
        soup, ["Market", "Style", "Styles", "Classification"]
    )
    category_from_json = _string_value(product.value.get("category")) if product else None
    if market:
        market_candidate = Candidate(
            _unique(re.split(r"\s*(?:,|·|\|)\s*", market.value)),
            market.source_type,
            market.source_path,
            market.confidence,
            market.raw_value,
        )
    elif product and category_from_json:
        market_candidate = _json_candidate(
            product,
            ".category",
            _unique(re.split(r"\s*(?:,|·|\|)\s*", category_from_json)),
            0.82,
        )
    else:
        market_candidate = None
    data["market_tags"] = _record(provenance, "market_tags", market_candidate) or []

    verification = _find_labeled_value(soup, ["Verification", "Authentication"])
    if verification is None:
        verification = _text_match_candidate(
            body_text,
            r"\b(Grailed Verified|Digitally Authenticated|Authenticated)\b",
            "verification marker",
            0.78,
        )
    data["verification_status"] = _record(
        provenance, "verification_status", verification
    )
    data["posted_relative"] = _record(
        provenance,
        "posted_relative",
        _text_match_candidate(
            body_text,
            r"\b(?:Posted|Listed)\s+((?:about\s+)?\d+\s+(?:minute|hour|day|week|month|year)s?\s+ago)\b",
            "Posted/Listed relative timestamp",
        ),
    )
    data["bumped_relative"] = _record(
        provenance,
        "bumped_relative",
        _text_match_candidate(
            body_text,
            r"\b(?:Bumped|Updated)\s+((?:about\s+)?\d+\s+(?:minute|hour|day|week|month|year)s?\s+ago)\b",
            "Bumped/Updated relative timestamp",
        ),
    )

    if breadcrumb_list:
        raw_items = breadcrumb_list.value.get("itemListElement")
        items = raw_items if isinstance(raw_items, list) else []
        labels: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            nested = item.get("item") if isinstance(item.get("item"), dict) else {}
            name = _string_value(item.get("name") or nested.get("name"))
            if name:
                labels.append(name)
        if labels:
            data["breadcrumbs"] = _record(
                provenance,
                "breadcrumbs",
                _json_candidate(
                    breadcrumb_list, ".itemListElement[*].name", labels
                ),
            ) or []
    if not data["breadcrumbs"]:
        labels = _unique(
            [
                tag.get_text(" ", strip=True)
                for tag in soup.select(
                    'nav[aria-label*="breadcrumb" i] a, '
                    '[data-testid*="breadcrumb" i] a'
                )
            ]
        )
        if labels:
            data["breadcrumbs"] = _record(
                provenance,
                "breadcrumbs",
                Candidate(
                    labels,
                    "visible_dom",
                    'nav[aria-label*="breadcrumb" i] a, '
                    '[data-testid*="breadcrumb" i] a',
                    0.9,
                    labels,
                ),
            ) or []

    structured_images = _string_array(product.value.get("image")) if product else []
    og_image = _meta_candidate(soup, ['meta[property="og:image"]'], 0.86)
    if og_image and og_image.value not in structured_images:
        structured_images.append(og_image.value)
    data["images"] = _collect_images(soup, data["title"], structured_images)
    if data["images"]:
        provenance.append(
            {
                "field": "images",
                "source_type": "json_ld" if structured_images else "visible_dom",
                "source_path": (
                    'script[type="application/ld+json"] Product.image merged '
                    "with main/article img alt text"
                    if structured_images
                    else "main img, article img"
                ),
                "confidence": 0.9 if structured_images else 0.7,
                "raw_value": data["images"],
            }
        )

    if product is None:
        warnings.append(
            "No schema.org Product JSON-LD was found; extraction relied on "
            "visible DOM and metadata fallbacks."
        )
    if data["status"] == "unknown":
        warnings.append("Listing status could not be established confidently.")
    if not data["title"]:
        warnings.append("Listing title was not found.")

    return {
        "schema_version": "1.0",
        "extracted_at": extracted_at or datetime.now(UTC).isoformat(),
        "input_mode": input_mode,
        "page_title": page_title,
        "data": data,
        "provenance": provenance,
        "warnings": warnings,
    }
