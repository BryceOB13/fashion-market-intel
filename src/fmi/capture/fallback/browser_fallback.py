"""Generic Playwright browser collector base class.

Renders a public page in headless Chromium: the second of the two routes a
flow can use to read the same public pages. Supports optional proxy egress
(one URL or a round-robin list) and a fixed inter-request delay. The browser
context is configured by ``_get_launch_args`` and an init script that sets
``navigator.webdriver``, plugin and language properties; the optional
``playwright-stealth`` package is applied when it is installed. Every loaded
page is classified by ``fmi.capture.browser.classify_page``; anything that is
not content (a challenge page, an error page) is reported as an error record
or raised as ``AccessBlockedError`` and is never parsed into rows.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from fmi.capture.apis import AccessBlockedError
from fmi.capture.browser import PageClass, classify_page

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, Page, Playwright

logger = logging.getLogger(__name__)


class BrowserFallbackCollector:
    """Generic browser collector: rendered pages, optional proxy egress, fixed delay, page classification."""

    def __init__(
        self,
        headless: bool = True,
        proxy: str | None = None,
        *,
        delay_seconds: float = 1.0,
        proxy_rotation_threshold: int = 50,
        enable_stealth: bool = True,
    ) -> None:
        self.headless = headless
        self.proxy = proxy
        self.delay_seconds = max(0.0, float(delay_seconds))
        self.proxy_rotation_threshold = max(1, int(proxy_rotation_threshold))
        self.enable_stealth = enable_stealth

        # Proxy rotation state
        self._proxy_list: list[str] = self._parse_proxy_list()
        self._proxy_index = 0
        self._request_count = 0

        # Browser resources
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    def __enter__(self) -> "BrowserFallbackCollector":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def _parse_proxy_list(self) -> list[str]:
        """Parse FMI_PROXY_LIST environment variable into a list of proxy URLs.

        Falls back to FMI_PROXY_URL or the instance's proxy parameter.
        Returns empty list if no proxies are configured.
        """
        proxy_list_str = os.environ.get("FMI_PROXY_LIST", "").strip()
        proxies: list[str] = []

        if proxy_list_str:
            # Parse comma-separated proxy URLs
            for proxy_url in proxy_list_str.split(","):
                proxy_url = proxy_url.strip()
                if proxy_url:
                    proxies.append(proxy_url)
            proxies = list(dict.fromkeys(proxies))
            logger.debug("Parsed %d proxies from FMI_PROXY_LIST", len(proxies))

        # Fall back to single proxy URL
        if not proxies:
            single_proxy = os.environ.get("FMI_PROXY_URL")
            if single_proxy and single_proxy.strip():
                proxies.append(single_proxy.strip())
                logger.debug("Using single proxy from FMI_PROXY_URL")

        # Fall back to instance proxy parameter
        constructor_proxy = self.proxy.strip() if self.proxy else ""
        if not proxies and constructor_proxy:
            proxies.append(constructor_proxy)
            logger.debug("Using proxy from constructor parameter")

        return proxies

    def _next_proxy(self) -> str | None:
        """Get next proxy URL from the rotation list (round-robin).

        Returns None if no proxies are configured.
        """
        if not self._proxy_list:
            return None

        proxy = self._proxy_list[self._proxy_index]
        self._proxy_index = (self._proxy_index + 1) % len(self._proxy_list)
        return proxy

    def _get_proxy_options(self, proxy_url: str | None) -> dict[str, str] | None:
        """Convert proxy URL to Playwright proxy options."""
        if not proxy_url:
            return None

        parsed = urlsplit(proxy_url)
        if not parsed.scheme or not parsed.hostname:
            raise ValueError(f"proxy must be an absolute URL, got {proxy_url!r}")

        hostname = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        server = f"{parsed.scheme}://{hostname}"
        if parsed.port:
            server += f":{parsed.port}"

        proxy_options = {"server": server}
        if parsed.username:
            proxy_options["username"] = unquote(parsed.username)
        if parsed.password:
            proxy_options["password"] = unquote(parsed.password)

        return proxy_options

    def _maybe_rotate_proxy(self) -> None:
        """Rotate before the first request beyond the configured threshold."""
        if len(self._proxy_list) <= 1:
            return

        if self._request_count >= self.proxy_rotation_threshold:
            logger.info("Rotating proxy after %d requests", self._request_count)
            self._recreate_context()
            self._request_count = 0

    def _recreate_context(self) -> None:
        """Atomically replace the context, reusing a connected browser."""
        old_context = self._context
        old_browser = self._browser
        old_playwright = self._playwright
        proxy_index = self._proxy_index
        proxy_url = self._next_proxy()
        proxy_options = self._get_proxy_options(proxy_url) if proxy_url else None

        browser_connected = False
        if old_browser is not None:
            try:
                browser_connected = old_browser.is_connected()
            except Exception:
                logger.debug("Could not inspect browser connection state", exc_info=True)

        launched_browser = not browser_connected
        candidate_playwright = None if launched_browser else old_playwright
        candidate_browser = None if launched_browser else old_browser
        candidate_context: BrowserContext | None = None

        try:
            if launched_browser:
                from playwright.sync_api import sync_playwright

                candidate_playwright = sync_playwright().start()
                candidate_browser = candidate_playwright.chromium.launch(
                    headless=self.headless,
                    args=self._get_launch_args(),
                )

            if candidate_browser is None:
                raise RuntimeError("Playwright did not create a browser")

            context_options: dict[str, Any] = {
                "viewport": {"width": 1440, "height": 1200},
                "locale": "en-US",
                "timezone_id": "America/New_York",
                "color_scheme": "light",
            }
            if proxy_options is not None:
                context_options["proxy"] = proxy_options
            candidate_context = candidate_browser.new_context(**context_options)
            self._apply_stealth_measures(candidate_context)
        except Exception:
            self._proxy_index = proxy_index
            if candidate_context is not None:
                try:
                    candidate_context.close()
                except Exception:
                    logger.debug("Failed to close replacement context", exc_info=True)
            if launched_browser:
                try:
                    if candidate_browser is not None:
                        candidate_browser.close()
                except Exception:
                    logger.debug("Failed to close replacement browser", exc_info=True)
                try:
                    if candidate_playwright is not None:
                        candidate_playwright.stop()
                except Exception:
                    logger.debug("Failed to stop replacement Playwright", exc_info=True)
                for stale_resource in (old_context, old_browser):
                    try:
                        if stale_resource is not None:
                            stale_resource.close()
                    except Exception:
                        logger.debug("Failed to close stale browser resource", exc_info=True)
                try:
                    if old_playwright is not None:
                        old_playwright.stop()
                except Exception:
                    logger.debug("Failed to stop stale Playwright", exc_info=True)
                self._context = None
                self._browser = None
                self._playwright = None
            raise

        self._playwright = candidate_playwright
        self._browser = candidate_browser
        self._context = candidate_context

        if old_context is not None and old_context is not candidate_context:
            try:
                old_context.close()
            except Exception:
                logger.debug("Failed to close superseded context", exc_info=True)
        if launched_browser:
            try:
                if old_browser is not None and old_browser is not candidate_browser:
                    old_browser.close()
            except Exception:
                logger.debug("Failed to close disconnected browser", exc_info=True)
            try:
                if old_playwright is not None and old_playwright is not candidate_playwright:
                    old_playwright.stop()
            except Exception:
                logger.debug("Failed to stop superseded Playwright", exc_info=True)

        if proxy_url:
            logger.debug("Created new context with proxy: %s", proxy_url.rsplit("@", 1)[-1])

    def _get_launch_args(self) -> list[str]:
        """Chromium launch arguments for the collector's browser context.

        The ``AutomationControlled`` Blink feature is disabled. The sandbox
        and the same-origin policy are left at Chromium's defaults.
        """
        args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-features=IsolateOrigins,site-per-process",
            "--disable-dev-shm-usage",
        ]
        return args

    def _apply_stealth_measures(self, context: BrowserContext) -> None:
        """Configure the browser context's navigator properties.

        Adds an init script that sets ``navigator.webdriver``, plugin and
        language properties; additionally applies the optional
        ``playwright-stealth`` package when it is installed and
        ``enable_stealth`` is set. Listed in docs/GRAILED_ENGINE.md.
        """
        # Baseline context script
        stealth_script = """
        Object.defineProperty(navigator, 'webdriver', {
            get: () => undefined
        });
        Object.defineProperty(navigator, 'plugins', {
            get: () => [1, 2, 3, 4, 5]
        });
        Object.defineProperty(navigator, 'languages', {
            get: () => ['en-US', 'en']
        });
        """

        try:
            context.add_init_script(stealth_script)
            logger.debug("Applied baseline context script")
        except Exception as exc:
            logger.warning("Failed to apply baseline context script: %s", exc)

        # Apply the optional context plugin if it is installed
        if self.enable_stealth:
            try:
                from playwright_stealth import stealth_sync

                stealth_sync(context)
                logger.debug("Applied optional browser context plugin")
            except ImportError:
                logger.debug("playwright-stealth not installed, using the baseline script only")
            except Exception as exc:
                logger.warning("Failed to apply playwright-stealth: %s", exc)

    def start(self) -> "BrowserFallbackCollector":
        """Start Playwright and create the first browser context."""
        if self._context is not None and self._browser is not None:
            try:
                if self._browser.is_connected():
                    return self
            except Exception:
                logger.debug("Could not inspect browser connection state", exc_info=True)

        try:
            self._recreate_context()
        except Exception:
            self.close()
            raise
        return self

    def close(self) -> None:
        """Close all Playwright resources and reset rotation state."""
        for resource in (self._context, self._browser):
            try:
                if resource is not None:
                    resource.close()
            except Exception:
                pass
        try:
            if self._playwright is not None:
                self._playwright.stop()
        except Exception:
            pass
        self._context = None
        self._browser = None
        self._playwright = None
        self._request_count = 0
        self._proxy_index = 0

    def _new_page(self) -> Page:
        self.start()
        self._maybe_rotate_proxy()
        if self._context is None:
            raise RuntimeError("browser context was not created")
        page = self._context.new_page()
        if len(self._proxy_list) > 1:
            self._request_count += 1
        return page

    @staticmethod
    def _close_page(page: Page) -> None:
        try:
            page.close()
        except Exception:
            logger.debug("Failed to close browser page", exc_info=True)

    # Abstract methods to be implemented by source-specific collectors
    def extract_page_data(self, url: str) -> dict[str, Any]:
        """Extract structured data from a page URL.
        
        This is the main extraction method that source-specific collectors
        should implement.
        """
        raise NotImplementedError("extract_page_data must be implemented by subclass")

    def collect_page_urls(self, source_url: str) -> list[str]:
        """Collect URLs to scrape from a source page (search, hub, etc.).
        
        This method should be implemented by source-specific collectors
        for gathering URLs to process.
        """
        raise NotImplementedError("collect_page_urls must be implemented by subclass")

    def _load_and_classify_page(self, page: Page, url: str) -> tuple[int | None, str, PageClass]:
        """Load a URL and classify the resulting page."""
        from playwright.sync_api import Error as PlaywrightError
        
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            status = response.status if response is not None else None
            html = page.content()
            title = page.title()
            page_class = classify_page(status, html, title)
            return status, html, page_class
        except PlaywrightError as exc:
            raise AccessBlockedError(f"Failed to load page {url}: {exc}")

    def _extract_json_ld(self, page: Page, selector: str = "script[type='application/ld+json']") -> dict | None:
        """Extract JSON-LD structured data from a page."""
        try:
            elements = page.locator(selector).all()
            for element in elements:
                content = element.text_content()
                if content:
                    try:
                        return json.loads(content.strip())
                    except json.JSONDecodeError:
                        continue
        except Exception:
            pass
        return None

    def bulk_collect(self, urls: Iterable[str]) -> Iterator[dict[str, Any]]:
        """Collect data from URLs sequentially with proxy rotation and fixed delay."""
        for index, url in enumerate(urls):
            if index:
                time.sleep(self.delay_seconds)

            try:
                yield self.extract_page_data(url)
            except Exception as exc:
                logger.error("Failed to collect %s: %s", url, exc)
                yield {
                    "_error": {
                        "type": "collection_failed",
                        "url": url,
                        "message": str(exc),
                    }
                }


__all__ = ["BrowserFallbackCollector"]