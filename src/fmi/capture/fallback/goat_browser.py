"""GOAT browser collector for product pages and variant prices."""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from typing import Any

from fmi.capture.fallback.browser_fallback import BrowserFallbackCollector
from fmi.capture.apis import AccessBlockedError
from fmi.capture.browser import PageClass, classify_page

logger = logging.getLogger(__name__)


class GoatBrowserCollector(BrowserFallbackCollector):
    """GOAT-specific browser collector with variant price endpoint capture."""

    def extract_page_data(self, product_url: str) -> dict[str, Any]:
        """Extract GOAT product data including variant prices if available."""

        page = self._new_page()
        try:
            # Setup network interception for variant endpoint
            variant_responses = []
            
            def handle_response(response):
                if "/product_variants/buy_bar_data" in response.url:
                    try:
                        variant_responses.append(response.json())
                    except Exception:
                        pass

            page.on("response", handle_response)

            # Load product page
            response = page.goto(product_url, wait_until="domcontentloaded", timeout=30_000)
            status = response.status if response is not None else None
            html = page.content()
            page_class = classify_page(status, html, page.title())
            
            if page_class is not PageClass.CONTENT:
                return {
                    "_error": {
                        "type": "access_challenge"
                        if page_class is PageClass.CHALLENGE
                        else "error",
                        "url": product_url,
                        "http_status": status,
                    }
                }

            # Wait for product data
            page.wait_for_selector("script#__NEXT_DATA__", timeout=15_000)
            raw = page.locator("script#__NEXT_DATA__").text_content() or ""
            payload = json.loads(raw)
            
            # Extract product template
            product_template = (
                (payload.get("props") or {}).get("pageProps") or {}
            ).get("productTemplate")
            
            if not isinstance(product_template, dict):
                return {
                    "_error": {
                        "type": "missing_product_template",
                        "url": product_url,
                        "http_status": status,
                    }
                }

            # Extract product ID for variant endpoint
            product_id = product_template.get("id")
            country_code = product_template.get("countryCode", "US")
            
            if product_id:
                # Try to trigger variant endpoint if not already captured
                # GOAT loads variant data via XHR after page load
                try:
                    page.wait_for_timeout(3000)  # Give more time for initial load
                    
                    # Method 1: Try to trigger via simulated interaction
                    size_selectors = page.locator("[data-testid*='size'], [class*='size'], button[aria-label*='size'], select").all()
                    if size_selectors and len(size_selectors) > 0:
                        try:
                            size_selectors[0].click()
                            page.wait_for_timeout(1500)
                        except Exception:
                            pass
                    
                    # Method 2: Try to find and click buy buttons
                    buy_buttons = page.locator("[data-testid*='buy'], button:has-text('Buy'), [aria-label*='buy']").all()
                    if buy_buttons and len(buy_buttons) > 0:
                        try:
                            buy_buttons[0].click()
                            page.wait_for_timeout(1500)
                        except Exception:
                            pass
                    
                    # Method 3: Directly fetch variant endpoint if we have product ID
                    # This is more reliable than waiting for page interaction
                    if not variant_responses:
                        try:
                            # Try to make the API call directly with proper headers
                            variant_url = f"https://www.goat.com/web-api/v1/product_variants/buy_bar_data?productTemplateId={product_id}&countryCode={country_code}"
                            variant_response = page.evaluate(f"""async () => {{
                                try {{
                                    const response = await fetch('{variant_url}', {{
                                        headers: {{
                                            'Accept': 'application/json',
                                            'Content-Type': 'application/json',
                                            'User-Agent': window.navigator.userAgent,
                                            'Referer': '{product_url}'
                                        }},
                                        credentials: 'include'
                                    }});
                                    if (response.ok) {{
                                        return await response.json();
                                    }} else {{
                                        console.log('Variant fetch failed:', response.status, response.statusText);
                                        return null;
                                    }}
                                }} catch (err) {{
                                    console.log('Variant fetch error:', err);
                                    return null;
                                }}
                            }}""")
                            if variant_response:
                                variant_responses.append(variant_response)
                        except Exception:
                            pass
                            
                except Exception:
                    pass

            # Extract asking prices from variant responses
            asking_prices = self._extract_asking_prices(variant_responses)
            
            result = {
                "url": product_url,
                "product_template": product_template,
                "variant_responses": variant_responses,
                "asking_prices": asking_prices,
                "metadata": {
                    "http_status": status,
                    "product_id": product_id,
                    "captured_variant_responses": len(variant_responses),
                    "asking_prices_count": len(asking_prices),
                }
            }

            # If no variant responses were captured, add a note
            if not variant_responses:
                result["_warning"] = "No variant buy_bar_data responses captured"
            elif not asking_prices:
                result["_warning"] = "No asking prices found in variant responses"

            return result

        except (json.JSONDecodeError, Exception) as exc:
            return {
                "_error": {
                    "type": "parse_error",
                    "url": product_url,
                    "message": str(exc),
                }
            }
        finally:
            self._close_page(page)

    def collect_page_urls(self, browse_url: str) -> list[str]:
        """Collect product URLs from GOAT browse/search pages."""
        page = self._new_page()
        try:
            response = page.goto(browse_url, wait_until="domcontentloaded", timeout=30_000)
            status = response.status if response is not None else None
            initial_html = page.content()
            
            if classify_page(status, initial_html, page.title()) is not PageClass.CONTENT:
                raise AccessBlockedError(f"GOAT page returned an access challenge: {browse_url}")

            # Wait for product cards
            page.wait_for_selector('a[href*="/sneakers/"]', timeout=20_000)
            
            # Scroll to load more products
            previous_height = -1
            stable_rounds = 0
            for _ in range(5):  # Fewer scrolls for GOAT
                height = int(page.evaluate("document.body.scrollHeight"))
                page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                page.wait_for_timeout(1000)
                if height == previous_height:
                    stable_rounds += 1
                    if stable_rounds >= 2:
                        break
                else:
                    stable_rounds = 0
                previous_height = height

            # Extract product URLs
            hrefs = page.locator('a[href*="/sneakers/"]').evaluate_all(
                "els => els.map(el => el.href)"
            )
            
            # Filter and deduplicate
            urls = []
            for href in hrefs:
                url = str(href).split("?", 1)[0]
                if url and "goat.com/sneakers/" in url and url not in urls:
                    urls.append(url)
            
            return urls

        finally:
            self._close_page(page)

    # Convenience methods
    def _extract_asking_prices(self, variant_responses: list[dict]) -> list[dict]:
        """Extract asking prices from variant buy_bar_data responses.
        
        According to GOAT_PRICE_METADATA.md, actual asking prices come from
        the variant endpoint, not from product_template.specialDisplayPriceCents
        which is retail/reference price.
        """
        prices = []
        for response in variant_responses:
            if not isinstance(response, dict):
                continue
                
            variants = response.get("variants") or []
            for variant in variants:
                if not isinstance(variant, dict):
                    continue
                    
                # Extract lowest price cents from variant data
                lowest_price = variant.get("lowestPriceCents")
                instant_ship_lowest_price = variant.get("instantShipLowestPriceCents")
                size_option = variant.get("sizeOption", {})
                
                if isinstance(lowest_price, dict) and "amount" in lowest_price:
                    price_amount = lowest_price.get("amount")
                    price_currency = lowest_price.get("currency", "USD")
                    
                    if price_amount is not None:
                        prices.append({
                            "size": size_option.get("value") if isinstance(size_option, dict) else None,
                            "shoe_condition": variant.get("shoeCondition"),
                            "box_condition": variant.get("boxCondition"),
                            "stock_status": variant.get("stockStatus"),
                            "asking_price": Decimal(str(price_amount)) / Decimal("100"),  # cents to dollars
                            "currency": price_currency,
                            "instant_ship": False,
                            "source": "lowestPriceCents",
                        })
                
                if isinstance(instant_ship_lowest_price, dict) and "amount" in instant_ship_lowest_price:
                    price_amount = instant_ship_lowest_price.get("amount")
                    price_currency = instant_ship_lowest_price.get("currency", "USD")
                    
                    if price_amount is not None:
                        prices.append({
                            "size": size_option.get("value") if isinstance(size_option, dict) else None,
                            "shoe_condition": variant.get("shoeCondition"),
                            "box_condition": variant.get("boxCondition"),
                            "stock_status": variant.get("stockStatus"),
                            "asking_price": Decimal(str(price_amount)) / Decimal("100"),  # cents to dollars
                            "currency": price_currency,
                            "instant_ship": True,
                            "source": "instantShipLowestPriceCents",
                        })
        
        return prices

    def extract_product_data(self, product_url: str) -> dict[str, Any]:
        """Alias for extract_page_data."""
        return self.extract_page_data(product_url)

    def collect_product_urls(self, browse_url: str) -> list[str]:
        """Alias for collect_page_urls."""
        return self.collect_page_urls(browse_url)


__all__ = ["GoatBrowserCollector"]