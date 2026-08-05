"""Browser collector for SSENSE designer retail-price reference pages.

STATUS: not wired into any flow or CLI command, and ssense.com is
deliberately absent from the scope registry (``fmi.capture.scope_gate``).
The module is kept as a reference implementation of JSON-LD-first product
extraction on a rendered page.

What it extracts, when given a rendered product page:
- designer brand, product name and retail (MSRP) price from JSON-LD
  structured data, falling back to the DOM when structured data is absent
- season / collection / material attribution where the page states it

A page that is not classified as content is returned as an error record
(product pages) or raised as ``AccessBlockedError`` (listing pages); it is
never parsed.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from fmi.capture.fallback.browser_fallback import BrowserFallbackCollector
from fmi.capture.apis import AccessBlockedError
from fmi.capture.browser import PageClass

logger = logging.getLogger(__name__)


class SsenseBrowserCollector(BrowserFallbackCollector):
    """SSENSE browser collector for designer retail price reference."""

    def __init__(
        self,
        headless: bool = True,
        proxy: str | None = None,
        *,
        delay_seconds: float = 3.0,  # conservative request spacing
        proxy_rotation_threshold: int = 20,
        enable_stealth: bool = True,
    ):
        super().__init__(
            headless=headless,
            proxy=proxy,
            delay_seconds=delay_seconds,
            proxy_rotation_threshold=proxy_rotation_threshold,
            enable_stealth=enable_stealth,
        )
        # SSENSE-specific configuration
        self._designer_patterns = self._load_designer_patterns()

    def _load_designer_patterns(self) -> dict[str, re.Pattern]:
        """Designer brand patterns for SSENSE URL matching."""
        # Major designer brands on SSENSE (for URL pattern matching)
        designers = [
            "balenciaga", "gucci", "prada", "saint-laurent", "dior",
            "givenchy", "versace", "fendi", "burberry", "loewe",
            "valentino", "off-white", "vetements", "rick-owens",
            "acne-studios", "ami", "stone-island", "moncler",
        ]
        return {
            designer: re.compile(rf"/{designer}/", re.IGNORECASE)
            for designer in designers
        }

    def extract_page_data(self, url: str) -> dict[str, Any]:
        """Extract SSENSE product page for designer price reference.
        
        Strategy:
        1. Load with full browser rendering (the page is JS-rendered)
        2. Wait for product content to render
        3. Extract JSON-LD structured data (primary source)
        4. Fall back to DOM extraction if structured data unavailable
        5. Capture comprehensive designer metadata
        """
        from playwright.sync_api import Error as PlaywrightError

        page = self._new_page()
        try:
            status, html, page_class = self._load_and_classify_page(page, url)
            
            if page_class is not PageClass.CONTENT:
                error_type = "access_challenge" if page_class is PageClass.CHALLENGE else "error"
                return {
                    "_error": {
                        "type": error_type,
                        "url": url,
                        "http_status": status,
                        "message": "SSENSE page was not served as content",
                    },
                    "_designer_reference_failed": True,
                }

            # SSENSE product pages need time to render fully
            page.wait_for_load_state("networkidle", timeout=20_000)
            
            # Wait for product content - SSENSE has various selectors
            selectors_to_try = [
                "[data-testid='product-details']",
                ".product-details",
                "[data-product-id]",
                "script[type='application/ld+json']",
            ]
            
            for selector in selectors_to_try:
                try:
                    page.wait_for_selector(selector, timeout=10_000, state="attached")
                    break
                except Exception:
                    continue
            
            # Get final rendered HTML
            html = page.content()
            
            # Extract using SSENSE adapter
            from fmi.capture.adapters.ssense import SsenseAdapter
            
            adapter = SsenseAdapter()
            import datetime
            observed_at = datetime.datetime.now()
            parsed = adapter.parse(html, url, observed_at)
            
            # Combine with browser-specific metadata
            result = parsed.intake_row
            result["_qa_flags"] = parsed.qa_flags
            result["_browser_captured"] = True
            result["_page_class"] = page_class.value if hasattr(page_class, "value") else str(page_class)
            result["_browser_rendered"] = True
            result["_designer_price_reference"] = True
            
            # Extract additional designer metadata
            try:
                # JSON-LD data
                json_ld = self._extract_json_ld(page)
                if json_ld:
                    result["_json_ld"] = json_ld
                
                # Product images (important for designer verification)
                images = page.locator(".product-image img").evaluate_all(
                    "els => els.map(el => ({src: el.src, alt: el.alt}))"
                )
                if images:
                    result["_product_images"] = images
                
                # Designer-specific elements
                designer_elements = page.locator("[data-designer]").evaluate_all(
                    "els => els.map(el => el.getAttribute('data-designer'))"
                )
                if designer_elements:
                    result["_designer_attributes"] = list(filter(None, designer_elements))
                
                # Price elements (for validation)
                price_elements = page.locator(".price, [data-price]").evaluate_all(
                    "els => els.map(el => ({text: el.textContent, 'data-price': el.getAttribute('data-price')}))"
                )
                if price_elements:
                    result["_price_elements"] = price_elements
                
                # Collection/season info
                collection_info = page.locator("[data-collection], [data-season]").evaluate_all(
                    "els => els.reduce((acc, el) => {"
                    "  const collection = el.getAttribute('data-collection');"
                    "  const season = el.getAttribute('data-season');"
                    "  if (collection) acc.collections = [...(acc.collections || []), collection];"
                    "  if (season) acc.seasons = [...(acc.seasons || []), season];"
                    "  return acc;"
                    "}, {})"
                )
                if collection_info:
                    result["_collection_metadata"] = collection_info
                    
            except Exception as e:
                logger.debug(f"Failed to extract additional SSENSE metadata: {e}")
                
            return result
            
        except (json.JSONDecodeError, PlaywrightError) as exc:
            return {
                "_error": {
                    "type": "parse_error",
                    "url": url,
                    "message": str(exc),
                },
                "_designer_reference_failed": True,
            }
        finally:
            self._close_page(page)

    def collect_page_urls(self, source_url: str) -> list[str]:
        """Collect SSENSE product URLs from designer/category pages.
        
        SSENSE URL patterns:
        - Designer pages: /en-us/men/designers/balenciaga
        - Category pages: /en-us/men/clothing/t-shirts
        - Collection pages: /en-us/women/designers/gucci/collection/fall-2026
        
        Pagination is JS-driven, so listing pages need full browser rendering.
        """
        page = self._new_page()
        try:
            status, html, page_class = self._load_and_classify_page(page, source_url)
            
            if page_class is not PageClass.CONTENT:
                raise AccessBlockedError(
                    f"SSENSE page returned an access challenge: {source_url}"
                )
            
            # Wait for product grid to load
            page.wait_for_selector("[data-testid='product-grid'], .product-grid, .product-tile", 
                                  timeout=20_000)
            
            # SSENSE often uses infinite scroll or "load more"
            previous_height = -1
            stable_rounds = 0
            max_scrolls = 15  # Conservative for premium site
            
            for _ in range(max_scrolls):
                height = int(page.evaluate("document.body.scrollHeight"))
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(2000)  # SSENSE can be slow to load
                
                # Check for "Load More" button
                load_more = page.locator("button:has-text('Load More'), button:has-text('Show More')").first
                if load_more.is_visible():
                    try:
                        load_more.click()
                        page.wait_for_timeout(1500)
                    except Exception:
                        pass
                
                if height == previous_height:
                    stable_rounds += 1
                    if stable_rounds >= 2:
                        break
                else:
                    stable_rounds = 0
                previous_height = height
            
            # Extract product links - SSENSE patterns
            hrefs = page.locator('a[href*="/product/"]').evaluate_all(
                "els => els.map(el => el.href)"
            )
            
            # Filter and deduplicate
            urls = []
            seen = set()
            for href in hrefs:
                url = str(href).split("?", 1)[0]  # Remove query params
                if url and url not in seen and "/product/" in url:
                    # Ensure full URL
                    if not url.startswith("http"):
                        url = f"https://www.ssense.com{url}" if not url.startswith("//") else f"https:{url}"
                    
                    # Filter for designer products
                    if any(pattern.search(url) for pattern in self._designer_patterns.values()):
                        urls.append(url)
                        seen.add(url)
            
            logger.info(f"Collected {len(urls)} SSENSE designer product URLs from {source_url}")
            return urls
            
        finally:
            self._close_page(page)

    def collect_designer_urls(self, designer: str, gender: str = "men") -> list[str]:
        """Collect URLs for a specific designer."""
        base_url = f"https://www.ssense.com/en-us/{gender}/designers/{designer.lower()}"
        return self.collect_page_urls(base_url)

    def collect_designer_price_references(self, designers: list[str]) -> dict[str, list[dict]]:
        """Collect price references for multiple designers.
        
        Returns: {designer: [product_data, ...]}
        """
        references = {}
        
        for designer in designers:
            logger.info(f"Collecting price references for {designer}")
            
            try:
                # Get product URLs
                urls = self.collect_designer_urls(designer, gender="men")
                if not urls:
                    urls = self.collect_designer_urls(designer, gender="women")
                
                # Collect product data (sample for efficiency)
                sample_urls = urls[:10]  # Sample size for reference
                designer_data = []
                
                for url in sample_urls:
                    try:
                        data = self.extract_page_data(url)
                        if "_error" not in data:
                            designer_data.append(data)
                        # Rate limiting
                        import time
                        time.sleep(self.delay_seconds)
                    except Exception as e:
                        logger.debug(f"Failed to collect {url}: {e}")
                
                references[designer] = designer_data
                logger.info(f"Collected {len(designer_data)} price references for {designer}")
                
            except Exception as e:
                logger.error(f"Failed to collect designer {designer}: {e}")
                references[designer] = []
        
        return references

    # Alias methods
    def extract_product_data(self, url: str) -> dict[str, Any]:
        """Alias for extract_page_data."""
        return self.extract_page_data(url)

    def collect_product_urls(self, source_url: str) -> list[str]:
        """Alias for collect_page_urls."""
        return self.collect_page_urls(source_url)


__all__ = ["SsenseBrowserCollector"]