"""Test suite for Vinted and Mercari collectors and adapters."""

import unittest
from datetime import datetime
from unittest.mock import Mock, patch

from fmi.capture.adapters.vinted import VintedAdapter
from fmi.capture.adapters.mercari import MercariAdapter
from fmi.capture.adapters.base import AdapterContractError
from fmi.capture.fallback.vinted_browser import VintedBrowserCollector
from fmi.capture.fallback.mercari_browser import MercariBrowserCollector
from fmi.capture.apis import AccessBlockedError


class TestVintedAdapter(unittest.TestCase):
    """Test Vinted adapter parsing."""
    
    def setUp(self):
        self.adapter = VintedAdapter()
        self.observed_at = datetime.now()
    
    def test_parse_minimal_html(self):
        """Test parsing minimal HTML."""
        html = """
        <html>
            <div class="new-item-box__title">Test Dress</div>
            <div class="new-item-box__price">€25.00</div>
            <div class="new-item-box__brand">Zara</div>
        </html>
        """
        
        result = self.adapter.parse(html, "https://www.vinted.com/items/123", self.observed_at)
        
        self.assertEqual(result.intake_row["item_name"], "Test Dress")
        self.assertEqual(result.intake_row["brand"], "Zara")
        self.assertEqual(result.intake_row["asking_price"], "25")
        self.assertEqual(result.intake_row["currency"], "EUR")
    
    def test_parse_with_size_condition(self):
        """Test parsing with size and condition."""
        html = """
        <html>
            <div class="new-item-box__title">Test Item</div>
            <div class="new-item-box__price">£15.00</div>
            <div class="new-item-box__size">M</div>
            <div class="new-item-box__condition">Very good</div>
        </html>
        """
        
        result = self.adapter.parse(html, "https://www.vinted.com/items/456", self.observed_at)
        
        self.assertEqual(result.intake_row["size_label"], "M")
        self.assertEqual(result.intake_row["condition_raw"], "Very good")
    
    def test_parse_sold_item(self):
        """Test parsing sold item."""
        html = """
        <html>
            <div class="new-item-box__title">Sold Dress</div>
            <div class="new-item-box__price">€35.00</div>
            <div class="status-label--sold">Sold</div>
        </html>
        """
        
        result = self.adapter.parse(html, "https://www.vinted.com/items/789", self.observed_at)
        
        from fmi.vocab.controlled_values import ListingStatus
        self.assertEqual(result.intake_row["status"], ListingStatus.SOLD.value)
        self.assertTrue("sold_page_price_unmapped" in result.qa_flags)


class TestMercariAdapter(unittest.TestCase):
    """Test Mercari adapter - retired, no enumerable public route."""
    
    def setUp(self):
        self.adapter = MercariAdapter()
        self.observed_at = datetime.now()
    
    def test_parse_raises_error(self):
        """Test that Mercari adapter raises AdapterContractError."""
        html = """
        <html>
            <div class="item-detail-title">Test Item</div>
            <div class="item-detail-price">¥2500</div>
        </html>
        """
        
        with self.assertRaises(AdapterContractError) as context:
            self.adapter.parse(html, "https://jp.mercari.com/items/123", self.observed_at)
        
        self.assertIn("Mercari: adapter is unverified and retired", str(context.exception))
        self.assertIn("No enumerable public route", str(context.exception))


class TestVintedBrowserCollector(unittest.TestCase):
    """Test Vinted browser collector."""
    
    @patch('fmi.capture.fallback.vinted_browser.VintedBrowserCollector._new_page')
    def test_extract_page_data_success(self, mock_new_page):
        """Test successful page data extraction."""
        collector = VintedBrowserCollector(headless=True)
        
        # Mock page response
        mock_page = Mock()
        mock_page.goto.return_value = Mock(status=200)
        mock_page.content.return_value = """
        <html>
            <div class="new-item-box__title">Test Dress</div>
            <div class="new-item-box__price">€25.00</div>
            <div class="new-item-box__brand">Zara</div>
        </html>
        """
        mock_page.title.return_value = "Test Dress - Vinted"
        mock_page.wait_for_selector.return_value = None
        mock_page.locator.return_value.evaluate_all.return_value = []
        
        mock_new_page.return_value = mock_page
        
        result = collector.extract_page_data("https://www.vinted.com/items/123")
        
        self.assertNotIn("_error", result)
        self.assertTrue(result.get("_browser_captured"))
    
    @patch('fmi.capture.fallback.vinted_browser.VintedBrowserCollector._new_page')
    def test_extract_page_data_error(self, mock_new_page):
        """Test error handling."""
        collector = VintedBrowserCollector(headless=True)
        
        mock_page = Mock()
        mock_page.goto.return_value = Mock(status=403)
        mock_page.content.return_value = "<html>Access Denied</html>"
        mock_page.title.return_value = "Access Denied"
        
        mock_new_page.return_value = mock_page
        
        result = collector.extract_page_data("https://www.vinted.com/items/123")
        
        self.assertIn("_error", result)
        self.assertEqual(result["_error"]["type"], "access_challenge")


class TestMercariBrowserCollector(unittest.TestCase):
    """Test Mercari browser collector - retired, not collected."""
    
    def test_extract_page_data_returns_error(self):
        """Test that Mercari collector returns a not-collected error record."""
        collector = MercariBrowserCollector(headless=True)
        
        result = collector.extract_page_data("https://jp.mercari.com/items/123")
        
        self.assertIn("_error", result)
        self.assertEqual(result["_error"]["type"], "not_collected")
        self.assertIn("Mercari adapter retired", result["_error"]["message"])
    
    def test_collect_page_urls_raises_error(self):
        """Test that Mercari collector raises AccessBlockedError for URL collection."""
        collector = MercariBrowserCollector(headless=True)
        
        with self.assertRaises(AccessBlockedError) as context:
            collector.collect_page_urls("https://jp.mercari.com/search?keyword=dress")
        
        self.assertIn("no enumerable public route", str(context.exception))


if __name__ == "__main__":
    unittest.main()