"""SSENSE product page adapter - Designer price reference doctrine.

SSENSE is a premium fashion retailer providing retail (MSRP) prices for
designer brands. This serves as the reference price doctrine for Grailed
resale market analysis.

    DESIGNER PRICE REFERENCE DOCTRINE

Purpose: Establish retail price benchmarks for designer brands to compare
against Grailed resale prices. Enables:
- Retail vs resale price spread analysis
- Brand value retention metrics  
- Seasonal/collection price reference
- Market discount/premium calculations

    CALIBRATION STATUS: CALIBRATED, AND UNUSED PENDING A LIVE ROUTE

THE ADAPTER IS SOUND. The primary parse path
(window.INITIAL_STATE.products.current) is calibrated and verified
against Wayback-archived SSENSE product pages (2025 captures) -- prices
(regular vs markdown), brand, composition, and countryOrigin
spot-checked against the archived documents 2026-08-05. The JSON-LD /
__NEXT_DATA__ / class-based fallbacks below remain UNCALIBRATED
speculation and only run when INITIAL_STATE is absent.

NOTHING CALLS IT AS OF 2026-08-05, and that is a decision about the
SOURCE, not about this code:

- There is no automated origin route for ssense.com (measured
  2026-08-05); the origin is not collected.
- The archive route that fed it is RETIRED. A retail reference has to be
  live, and the 556 rows the archive harvest stored are a MEDIAN 378 DAYS
  OLD (min 256, max 578; measured 2026-08-05 over
  listing_snapshots.observed_at for source='SSENSE', N=556).
- Those 556 rows are still in the corpus but are EXCLUDED from the price
  ladder by default, as quality tier 'archived_msrp'
  (src/fmi/analytics/price_ladder.py); a caller must name the tier to
  read them.

THE ONE LEGITIMATE LIVE PATH BACK. An affiliate product feed: SSENSE
runs affiliate programs whose feeds ship current prices under a signed
agreement -- live, permissioned, first-party. Under such an agreement,
point this adapter at the feed and it works as calibrated. Until then
this file is kept, not deleted, precisely because the parse path is the
part that would be expensive to rebuild.

    EXPECTED DATA STRUCTURE (based on premium retail patterns)

- Product identity: Designer, collection, season, style code
- Retail pricing: MSRP in local currency
- Product attributes: Category, materials, sizing
- Availability: Retail stock status
- Designer metadata: Brand tier, collection narrative

    GRAILED MATCHUP STRATEGY

SSENSE retail prices will be matched to Grailed listings by:
1. Brand name normalization
2. Product style/code matching where available  
3. Category and attribute similarity
4. Seasonal/collection alignment
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, ClassVar

from fmi.capture.adapters.base import (
    ParsedObservation,
    SourceAdapter,
    class_fragment,
    class_fragments,
    dig,
    extract_next_data,
    find_json_ld,
    parse_breadcrumbs,
    set_extras,
    set_money,
    visible_text,
)
from fmi.vocab.controlled_values import ListingStatus, SourceRecordType


class SsenseAdapter(SourceAdapter):
    """SSENSE public product pages - Designer retail price reference."""

    SOURCE: ClassVar[str] = "SSENSE"
    ADAPTER_VERSION: ClassVar[str] = "2026.08.2"
    SOURCE_RECORD_TYPE: ClassVar[str] = SourceRecordType.PRODUCT.value
    # SSENSE is retail, not resale - these are reference prices
    IS_RETAIL_REFERENCE: ClassVar[bool] = True

    # Versioned selector constants. Product URLs, verified on archived
    # captures 2026-08-05, end in a numeric product id:
    #   /en-us/{men|women}/product/{brand-slug}/{name-slug}/{id}
    RX_URL_PRODUCT_ID: ClassVar[re.Pattern[str]] = re.compile(
        r"/product/[^/]+/[^/?#]+/(\d+)"
    )
    RX_DESIGNER_FROM_URL: ClassVar[re.Pattern[str]] = re.compile(
        r"/en-us/[^/]+/designers/([^/]+)"
    )
    # The hydration payload the site actually ships (measured 2026-08-05
    # on archived captures): a single inline JSON assignment, not Next.js.
    RX_INITIAL_STATE: ClassVar[re.Pattern[str]] = re.compile(
        r"window\.INITIAL_STATE\s*=\s*"
    )
    
    # Expected class patterns (to be verified)
    CLASS_PRODUCT_NAME: ClassVar[str] = "product-name"
    CLASS_DESIGNER_NAME: ClassVar[str] = "designer-name"
    CLASS_PRICE: ClassVar[str] = "price"
    CLASS_ORIGINAL_PRICE: ClassVar[str] = "original-price"
    CLASS_PRODUCT_DESCRIPTION: ClassVar[str] = "product-description"
    CLASS_CATEGORY: ClassVar[str] = "breadcrumb-item"
    CLASS_SIZE: ClassVar[str] = "size-option"
    CLASS_COLOR: ClassVar[str] = "color-option"
    CLASS_MATERIALS: ClassVar[str] = "materials-list"
    CLASS_SEASON: ClassVar[str] = "season"
    CLASS_STYLE_CODE: ClassVar[str] = "style-code"

    def parse(self, html: str, url: str, observed_at: datetime) -> ParsedObservation:
        """Parse SSENSE product page for designer retail price reference.
        
        Primary data sources (in order of preference):
        1. JSON-LD Product/Offer schemas
        2. __NEXT_DATA__ or similar hydration payload
        3. Structured class-based extraction
        4. Visible text patterns
        
        Only the INITIAL_STATE path is calibrated; see the module docstring.
        """
        row = self.blank_intake_row(url, observed_at)
        qa_flags: list[str] = ["designer_price_reference"]

        # Retail reference marker lives in raw_json extras: it is not an
        # intake column, and writing it as a row key violates the column
        # contract (finalize() rejects extra keys, measured 2026-08-05).
        set_extras(
            row,
            is_retail_reference=True,
            price_reference_type="retail_msrp",
            source_tier="premium_retailer",
        )

        # window.INITIAL_STATE.products.current is the page's own complete
        # record (calibrated 2026-08-05) and the ONLY place that separates
        # the regular retail price from a markdown, so it is read first.
        # JSON-LD carries only the current offer price, which cannot be
        # labeled retail_msrp when a markdown is in effect.
        state_product = self._extract_initial_state_product(html)
        if state_product is not None:
            self._parse_from_initial_state(row, qa_flags, state_product)
            qa_flags.append("initial_state_payload")
        else:
            json_ld_product = find_json_ld(html, "Product")
            if isinstance(json_ld_product, dict):
                self._parse_from_json_ld(row, qa_flags, json_ld_product, html)
                # The single JSON-LD offer price is whatever the shop asks
                # today; regular vs markdown is not stated, so the price
                # basis is flagged rather than silently trusted as MSRP.
                qa_flags.append("price_basis_json_ld_offer")
                set_extras(row, parse_path="json_ld")
            else:
                # Try Next.js hydration
                next_data = extract_next_data(html)
                if isinstance(next_data, dict):
                    self._parse_from_next_data(row, qa_flags, next_data)
                    set_extras(row, parse_path="next_data")
                else:
                    # Fall back to visible extraction
                    self._parse_from_visible(row, qa_flags, html, url)
                    qa_flags.append("no_structured_data")
                    set_extras(row, parse_path="visible_text")

        # URL-based extraction
        self._parse_from_url(row, qa_flags, url)

        # Designer price reference specific fields
        row["source_record_type"] = SourceRecordType.PRODUCT.value
        row["status"] = ListingStatus.ACTIVE.value  # Retail = always "available"
        
        # Retail price goes to asking_price (but it's MSRP, not resale ask)
        if row.get("asking_price"):
            set_extras(row, price_type="retail_msrp", is_reference_price=True)

        return self.finalize(row, qa_flags)

    @staticmethod
    def _extract_initial_state_product(html: str) -> dict | None:
        """window.INITIAL_STATE.products.current, or None.

        The state is one inline JSON literal assigned in a script tag, so
        raw_decode parses exactly one JSON value from the assignment and
        trailing scripts cannot corrupt the read. Any failure returns None
        and the caller falls through to JSON-LD; a redesign degrades into
        a weaker parse, never an exception.
        """
        match = SsenseAdapter.RX_INITIAL_STATE.search(html)
        if match is None:
            return None
        try:
            state, _ = json.JSONDecoder().raw_decode(html, match.end())
        except ValueError:
            return None
        current = dig(state, "products", "current") if isinstance(state, dict) else None
        return current if isinstance(current, dict) else None

    @staticmethod
    def _loc(value: Any) -> str | None:
        """SSENSE localizes strings as {"en": ..., "fr": ...}; take English."""
        if isinstance(value, dict):
            english = value.get("en")
            if isinstance(english, str) and english.strip():
                return english.strip()
            return None
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    def _parse_from_initial_state(
        self,
        row: dict[str, Any],
        qa_flags: list[str],
        current: dict,
    ) -> None:
        """Extract from window.INITIAL_STATE.products.current.

        Calibrated 2026-08-05 against archived captures (Nov 2025 era).
        Verified fields: id, productCode, gender, name/description/
        composition/primaryColor as {"en": ...} maps, brand.name.en,
        category.name.en, countryOrigin.nameByLanguage.en, inStock,
        creationDate, variants[].size, and price[] entries carrying BOTH
        the regular retail price and the current (possibly markdown)
        offer. Keeping regular and markdown separate is the whole point:
        a markdown ask must never be labeled as the retail MSRP.
        """
        loc = self._loc

        product_id = current.get("id")
        if product_id not in (None, ""):
            row["product_id"] = str(product_id)
            row["listing_id"] = str(product_id)

        row["item_name"] = loc(current.get("name"))

        brand = current.get("brand") if isinstance(current.get("brand"), dict) else {}
        brand_name = loc(brand.get("name"))
        if brand_name:
            row["brand_raw"] = brand_name
            row["brand"] = brand_name
            set_extras(row, designer=brand_name)

        gender = current.get("gender")
        if isinstance(gender, str) and gender.strip():
            row["department"] = gender.strip().title()

        category = current.get("category") if isinstance(current.get("category"), dict) else {}
        row["category"] = loc(category.get("name"))
        row["description"] = loc(current.get("description"))
        row["colors"] = loc(current.get("primaryColor"))
        row["materials"] = loc(current.get("composition"))

        style_code = current.get("productCode")
        if style_code not in (None, ""):
            row["sku_style_code"] = str(style_code)

        made_in = dig(current, "countryOrigin", "nameByLanguage", "en")

        # Price: SSENSE states the regular retail price and the current
        # offer separately. asking_price is what the shop asks at the
        # observed moment; when that is a markdown, the regular price goes
        # to original_price so the MSRP survives without conflation.
        prices = current.get("price")
        entry: dict | None = None
        if isinstance(prices, list):
            usd = [p for p in prices if isinstance(p, dict) and p.get("currency") == "USD"]
            entry = usd[0] if usd else next(
                (p for p in prices if isinstance(p, dict)), None
            )
        if entry is not None:
            regular = entry.get("regular")
            lowest = entry.get("lowest") if isinstance(entry.get("lowest"), dict) else {}
            offer = lowest.get("amount", regular)
            source = lowest.get("source")
            if offer is not None:
                row["asking_price"] = str(offer)
            if entry.get("currency"):
                row["currency"] = str(entry["currency"])
            # Measured 2026-08-05: lowest.source is "full_price" on an
            # undiscounted product and "markdown" on a discounted one. A
            # markdown is the only case where the regular price is a
            # separate fact worth a second column.
            is_markdown = source == "markdown" or (
                regular is not None and offer is not None and offer != regular
            )
            if regular is not None and offer is not None and is_markdown:
                row["original_price"] = str(regular)
                qa_flags.append("retail_markdown_observed")
            set_extras(
                row,
                retail_regular_price=regular,
                retail_current_price=offer,
                retail_price_source=source,
                retail_discount_percent=entry.get("discount"),
                retail_is_final_sale=lowest.get("isFinalSale"),
            )
        else:
            qa_flags.append("initial_state_no_price_entry")

        variants = current.get("variants")
        if isinstance(variants, list) and variants:
            sizes = [
                dig(v, "size", "name") for v in variants if isinstance(v, dict)
            ]
            sizes = [s for s in sizes if s]
            in_stock_sizes = [
                dig(v, "size", "name")
                for v in variants
                if isinstance(v, dict) and v.get("inStock")
            ]
            in_stock_sizes = [s for s in in_stock_sizes if s]
            first = variants[0] if isinstance(variants[0], dict) else {}
            set_extras(
                row,
                available_sizes=sizes or None,
                in_stock_sizes=in_stock_sizes or None,
                size_system_raw=dig(first, "size", "sizeSystem", "code"),
            )

        set_extras(
            row,
            made_in=made_in,
            in_stock=current.get("inStock"),
            product_created_at_raw=current.get("creationDate"),
            seo_keyword=loc(current.get("seoKeyword")),
            # The platform's own record, verbatim as served, so a better
            # parser next year can re-read this capture. URLs inside it
            # are archive-rewritten when the capture came from Wayback.
            source_record=current,
            state_path="window.INITIAL_STATE.products.current",
            parse_path="initial_state",
        )

    def _parse_from_json_ld(
        self,
        row: dict[str, Any],
        qa_flags: list[str],
        product: dict,
        html: str
    ) -> None:
        """Extract from JSON-LD Product schema."""
        row["item_name"] = product.get("name")
        product_id = product.get("productID")
        if product_id not in (None, ""):
            row["product_id"] = str(product_id)
            row["listing_id"] = str(product_id)
        
        # Brand/Designer
        brand = product.get("brand")
        if isinstance(brand, dict):
            brand_name = brand.get("name")
        else:
            brand_name = str(brand) if brand else None
        
        if brand_name:
            row["brand_raw"] = brand_name
            row["brand"] = brand_name
            set_extras(row, designer=brand_name)

        # Retail price from offers
        offers = product.get("offers")
        if isinstance(offers, dict):
            price = offers.get("price")
            price_currency = offers.get("priceCurrency")
            if price:
                row["asking_price"] = str(price)
            if price_currency:
                row["currency"] = price_currency
            set_extras(row, offer_availability=offers.get("availability"))

        # Product attributes
        row["description"] = product.get("description")
        row["colors"] = product.get("color")
        
        category = product.get("category")
        if category:
            # SSENSE categories are often hierarchical
            if isinstance(category, str):
                parts = [p.strip() for p in category.split("/") if p.strip()]
                if len(parts) >= 1:
                    row["department"] = parts[0]
                if len(parts) >= 2:
                    row["category"] = parts[1]
            else:
                row["category"] = str(category)

        # Additional product metadata
        set_extras(
            row,
            sku=product.get("sku"),
            gtin=product.get("gtin"),
            product_id=product.get("productID"),
            image_url=product.get("image"),
            condition=product.get("itemCondition"),
        )

    def _parse_from_next_data(
        self, 
        row: dict[str, Any], 
        qa_flags: list[str], 
        next_data: dict
    ) -> None:
        """Extract from Next.js hydration payload."""
        # SSENSE likely uses Next.js with product state in pageProps
        product_data = dig(next_data, "props", "pageProps", "product") or \
                      dig(next_data, "props", "pageProps", "productData")
        
        if not isinstance(product_data, dict):
            qa_flags.append("next_data_no_product")
            return

        # Extract from product data structure
        row["item_name"] = product_data.get("name")
        
        designer = product_data.get("designer") or product_data.get("brand")
        if designer:
            row["brand_raw"] = str(designer)
            row["brand"] = str(designer)
            set_extras(row, designer=designer)

        # Pricing
        price_data = product_data.get("price") or product_data.get("pricing")
        if isinstance(price_data, dict):
            retail_price = price_data.get("retail") or price_data.get("value")
            if retail_price:
                row["asking_price"] = str(retail_price)
            currency = price_data.get("currency")
            if currency:
                row["currency"] = currency
            # Sale price if available
            sale_price = price_data.get("sale") or price_data.get("discounted")
            if sale_price:
                set_extras(row, sale_price=str(sale_price))

        # Product details
        row["description"] = product_data.get("description")
        row["colors"] = product_data.get("color") or product_data.get("colorName")
        
        # Category/taxonomy
        category = product_data.get("category") or product_data.get("taxonomy")
        if category:
            if isinstance(category, dict):
                row["department"] = category.get("department")
                row["category"] = category.get("category")
                row["subcategory"] = category.get("subcategory")
            elif isinstance(category, str):
                row["category"] = category

        # Designer collection metadata
        set_extras(
            row,
            style_code=product_data.get("styleCode") or product_data.get("sku"),
            season=product_data.get("season"),
            collection=product_data.get("collection"),
            materials=product_data.get("materials") or product_data.get("composition"),
            made_in=product_data.get("madeIn"),
            retailer_product_id=product_data.get("id"),
        )

    def _parse_from_visible(
        self, 
        row: dict[str, Any], 
        qa_flags: list[str], 
        html: str, 
        url: str
    ) -> None:
        """Fallback to visible text and class-based extraction."""
        text = visible_text(html)
        
        # Try class-based extraction
        name = class_fragment(html, self.CLASS_PRODUCT_NAME)
        if name:
            row["item_name"] = name

        designer = class_fragment(html, self.CLASS_DESIGNER_NAME)
        if designer:
            row["brand_raw"] = designer
            row["brand"] = designer
            set_extras(row, designer=designer)

        price = class_fragment(html, self.CLASS_PRICE)
        if price:
            set_money(row, "asking_price", price, qa_flags)

        # Original price (MSRP before discount)
        original_price = class_fragment(html, self.CLASS_ORIGINAL_PRICE)
        if original_price:
            set_extras(row, original_retail_price=original_price)

        # Category from breadcrumbs
        crumbs = parse_breadcrumbs(html)
        if crumbs:
            # SSENSE breadcrumbs: Home > Men > Designers > Designer Name > Category > Product
            if len(crumbs) >= 2:
                row["department"] = crumbs[1]  # "Men" or "Women"
            if len(crumbs) >= 4:
                # Usually designer name at position 3
                if not row.get("brand"):
                    row["brand"] = crumbs[3]
            if len(crumbs) >= 5:
                row["category"] = crumbs[4]
            set_extras(row, breadcrumb_path=" > ".join(crumbs))

        # Size and color options
        sizes = class_fragments(html, self.CLASS_SIZE)
        if sizes:
            set_extras(row, available_sizes=sizes)
            # Take first as representative
            if sizes and not row.get("size_label"):
                row["size_label"] = sizes[0]

        colors = class_fragments(html, self.CLASS_COLOR)
        if colors:
            row["colors"] = ", ".join(colors)

        # Product details
        description = class_fragment(html, self.CLASS_PRODUCT_DESCRIPTION)
        if description:
            row["description"] = description

        materials = class_fragment(html, self.CLASS_MATERIALS)
        if materials:
            row["materials"] = materials

    def _parse_from_url(
        self, 
        row: dict[str, Any], 
        qa_flags: list[str], 
        url: str
    ) -> None:
        """Extract information from URL structure."""
        # Product ID from URL (the trailing numeric id). The URL is a
        # fallback identity only: a payload-supplied id always wins.
        product_match = self.RX_URL_PRODUCT_ID.search(url)
        if product_match:
            if not row.get("product_id"):
                row["product_id"] = product_match.group(1)
            if not row.get("listing_id"):
                row["listing_id"] = product_match.group(1)
            set_extras(row, url_product_id=product_match.group(1))

        # Designer from URL path
        designer_match = self.RX_DESIGNER_FROM_URL.search(url)
        if designer_match:
            designer_from_url = designer_match.group(1).replace("-", " ").title()
            if not row.get("brand"):
                row["brand"] = designer_from_url
                qa_flags.append("designer_from_url")
            set_extras(row, url_designer=designer_from_url)

        # Department from URL
        if "/en-us/men/" in url:
            row["department"] = "Men"
            set_extras(row, gender="men")
        elif "/en-us/women/" in url:
            row["department"] = "Women"
            set_extras(row, gender="women")

    def finalize(
        self, row: dict[str, Any], qa_flags: list[str]
    ) -> ParsedObservation:
        """Validate and finalize SSENSE retail price reference row."""
        # SSENSE is retail reference, not resale - adjust validation
        if row.get("asking_price") is None:
            qa_flags.append("no_retail_price")
        
        if row.get("brand") is None:
            qa_flags.append("no_designer_brand")
        
        # Add designer reference metadata
        set_extras(
            row,
            is_designer_reference=True,
            price_doctrine_type="retail_msrp",
            grailed_comparison_base=True,
        )
        
        return super().finalize(row, qa_flags)