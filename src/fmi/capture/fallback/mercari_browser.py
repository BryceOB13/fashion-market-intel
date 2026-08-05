"""Browser collector stub for Mercari product pages (retired; not collected)."""

from __future__ import annotations

import logging
from typing import Any

from fmi.capture.fallback.browser_fallback import BrowserFallbackCollector
from fmi.capture.apis import AccessBlockedError

logger = logging.getLogger(__name__)


class MercariBrowserCollector(BrowserFallbackCollector):
    """Mercari-specific browser collector for product pages."""

    def extract_page_data(self, url: str) -> dict[str, Any]:
        """No enumerable public route; returns a not-collected error record."""
        return {
            "_error": {
                "type": "not_collected",
                "url": url,
                "message": "Mercari adapter retired (2026-08-05). No enumerable public "
                           "route; adapter unverified and retired. Not collected.",
            }
        }

    def collect_page_urls(self, source_url: str) -> list[str]:
        """No enumerable public route; raises instead of returning URLs."""
        raise AccessBlockedError(
            "Mercari: no enumerable public route (2026-08-05); adapter "
            "unverified and retired. Not collected."
        )

    # Convenience alias methods
    def extract_product_data(self, url: str) -> dict[str, Any]:
        """Alias for extract_page_data."""
        return self.extract_page_data(url)

    def collect_product_urls_from_search(self, search_url: str) -> list[str]:
        """Alias for collect_page_urls."""
        return self.collect_page_urls(search_url)


__all__ = ["MercariBrowserCollector"]