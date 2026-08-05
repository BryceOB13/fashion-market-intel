"""Browser collector for Vinted product pages."""

from __future__ import annotations

import json
import logging
from typing import Any

from fmi.capture.fallback.browser_fallback import BrowserFallbackCollector
from fmi.capture.apis import AccessBlockedError
from fmi.capture.browser import PageClass, classify_page

logger = logging.getLogger(__name__)


class VintedBrowserCollector(BrowserFallbackCollector):
    """Vinted-specific browser collector for product pages."""

    def extract_page_data(self, url: str) -> dict[str, Any]:
        """Extract Vinted product page data using browser rendering."""
        from playwright.sync_api import Error as PlaywrightError

        page = self._new_page()
        try:
            status, html, page_class = self._load_and_classify_page(page, url)
            
            if page_class is not PageClass.CONTENT:
                return {
                    "_error": {
                        "type": "access_challenge"
                        if page_class is PageClass.CHALLENGE
                        else "error",
                        "url": url,
                        "http_status": status,
                    }
                }

            # Wait for core page content
            page.wait_for_selector(".new-item-box", timeout=15_000)
            
            # Extract structured data using the adapter pattern
            from fmi.capture.adapters.vinted import VintedAdapter
            
            adapter = VintedAdapter()
            # Use current time as observed_at
            import datetime
            observed_at = datetime.datetime.now()
            parsed = adapter.parse(html, url, observed_at)
            
            # Combine adapter output with browser-specific metadata
            result = parsed.intake_row
            result["_qa_flags"] = parsed.qa_flags
            result["_browser_captured"] = True
            result["_page_class"] = page_class.value if hasattr(page_class, "value") else str(page_class)
            
            # Extract additional metadata that might not be in adapter
            try:
                # Try to extract JSON-LD data if available
                json_ld = self._extract_json_ld(page)
                if json_ld:
                    result["_json_ld"] = json_ld
                    
                # Extract images
                images = page.locator(".item-image img").evaluate_all(
                    "els => els.map(el => el.src)"
                )
                if images:
                    result["_image_urls"] = images
                    
            except Exception as e:
                logger.debug(f"Failed to extract additional metadata: {e}")
                
            return result
            
        except (json.JSONDecodeError, PlaywrightError) as exc:
            return {
                "_error": {
                    "type": "parse_error",
                    "url": url,
                    "message": str(exc),
                }
            }
        finally:
            self._close_page(page)

    def collect_page_urls(self, source_url: str) -> list[str]:
        """Collect product URLs from Vinted search, browse, or category pages."""
        page = self._new_page()
        try:
            status, html, page_class = self._load_and_classify_page(page, source_url)
            
            if page_class is not PageClass.CONTENT:
                raise AccessBlockedError(f"Vinted page returned an access challenge: {source_url}")
            
            # Wait for product grid to load
            page.wait_for_selector(".new-item-box a[href*='/items/']", timeout=20_000)
            
            # Scroll to load more content
            previous_height = -1
            stable_rounds = 0
            max_scrolls = 20  # Conservative limit
            
            for _ in range(max_scrolls):
                height = int(page.evaluate("document.body.scrollHeight"))
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(1000)  # Wait for content to load
                
                if height == previous_height:
                    stable_rounds += 1
                    if stable_rounds >= 2:
                        break
                else:
                    stable_rounds = 0
                previous_height = height
            
            # Extract all product links
            hrefs = page.locator('a[href*="/items/"]').evaluate_all(
                "els => els.map(el => el.href)"
            )
            
            # Filter and deduplicate URLs
            urls = []
            seen = set()
            for href in hrefs:
                url = str(href).split("?", 1)[0]  # Remove query parameters
                if url and url not in seen and "/items/" in url:
                    # Ensure it's a full URL
                    if not url.startswith("http"):
                        url = f"https://www.vinted.com{url}" if not url.startswith("//") else f"https:{url}"
                    urls.append(url)
                    seen.add(url)
            
            return urls
            
        finally:
            self._close_page(page)

    # Convenience alias methods
    def extract_product_data(self, url: str) -> dict[str, Any]:
        """Alias for extract_page_data."""
        return self.extract_page_data(url)

    def collect_product_urls_from_search(self, search_url: str) -> list[str]:
        """Alias for collect_page_urls."""
        return self.collect_page_urls(search_url)


__all__ = ["VintedBrowserCollector"]