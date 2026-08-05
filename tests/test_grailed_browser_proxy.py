"""Unit tests for BrowserFallbackCollector proxy rotation and browser context."""

import os
import unittest
from unittest.mock import Mock, patch

from fmi.capture.fallback.grailed_browser import BrowserFallbackCollector


class TestProxyParsing(unittest.TestCase):
    """Test proxy URL parsing logic."""

    def setUp(self):
        # Clear environment variables before each test
        self._original_env = os.environ.copy()
        if "FMI_PROXY_LIST" in os.environ:
            del os.environ["FMI_PROXY_LIST"]
        if "FMI_PROXY_URL" in os.environ:
            del os.environ["FMI_PROXY_URL"]

    def tearDown(self):
        # Restore environment variables
        os.environ.clear()
        os.environ.update(self._original_env)

    def test_parse_proxy_list_empty(self):
        """Test parsing when no proxies are configured."""
        collector = BrowserFallbackCollector(proxy=None)
        proxies = collector._parse_proxy_list()
        self.assertEqual(proxies, [])

    def test_parse_proxy_list_from_env(self):
        """Test parsing FMI_PROXY_LIST environment variable."""
        os.environ["FMI_PROXY_LIST"] = (
            "http://proxy1.com:8080,http://proxy2.com:8080,http://user:pass@proxy3.com:8080"
        )
        collector = BrowserFallbackCollector(proxy=None)
        proxies = collector._parse_proxy_list()
        self.assertEqual(len(proxies), 3)
        self.assertEqual(proxies[0], "http://proxy1.com:8080")
        self.assertEqual(proxies[1], "http://proxy2.com:8080")
        self.assertEqual(proxies[2], "http://user:pass@proxy3.com:8080")

    def test_parse_proxy_list_with_spaces(self):
        """Test parsing FMI_PROXY_LIST with spaces."""
        os.environ["FMI_PROXY_LIST"] = "  http://proxy1.com:8080  ,  http://proxy2.com:8080  "
        collector = BrowserFallbackCollector(proxy=None)
        proxies = collector._parse_proxy_list()
        self.assertEqual(len(proxies), 2)
        self.assertEqual(proxies[0], "http://proxy1.com:8080")
        self.assertEqual(proxies[1], "http://proxy2.com:8080")

    def test_parse_proxy_list_empty_strings(self):
        """Test parsing FMI_PROXY_LIST with empty strings."""
        os.environ["FMI_PROXY_LIST"] = "http://proxy1.com:8080,,http://proxy2.com:8080,"
        collector = BrowserFallbackCollector(proxy=None)
        proxies = collector._parse_proxy_list()
        self.assertEqual(len(proxies), 2)
        self.assertEqual(proxies[0], "http://proxy1.com:8080")
        self.assertEqual(proxies[1], "http://proxy2.com:8080")

    def test_fallback_to_fmi_proxy_url(self):
        """Test fallback to FMI_PROXY_URL when FMI_PROXY_LIST is not set."""
        os.environ["FMI_PROXY_URL"] = "http://fallback-proxy.com:8080"
        collector = BrowserFallbackCollector(proxy=None)
        proxies = collector._parse_proxy_list()
        self.assertEqual(len(proxies), 1)
        self.assertEqual(proxies[0], "http://fallback-proxy.com:8080")

    def test_fallback_to_constructor_proxy(self):
        """Test fallback to constructor proxy parameter."""
        collector = BrowserFallbackCollector(proxy="http://constructor-proxy.com:8080")
        proxies = collector._parse_proxy_list()
        self.assertEqual(len(proxies), 1)
        self.assertEqual(proxies[0], "http://constructor-proxy.com:8080")

    def test_constructor_proxy_overrides_env(self):
        """Test constructor proxy parameter overrides environment variables."""
        os.environ["FMI_PROXY_URL"] = "http://env-proxy.com:8080"
        collector = BrowserFallbackCollector(proxy="http://constructor-proxy.com:8080")
        proxies = collector._parse_proxy_list()
        self.assertEqual(len(proxies), 1)
        # Constructor proxy should NOT override FMI_PROXY_URL - environment has priority
        self.assertEqual(proxies[0], "http://env-proxy.com:8080")

    def test_proxy_url_priority(self):
        """Test proxy source priority: FMI_PROXY_LIST > FMI_PROXY_URL > constructor."""
        # Test 1: FMI_PROXY_LIST has highest priority
        os.environ["FMI_PROXY_LIST"] = "http://list-proxy.com:8080"
        os.environ["FMI_PROXY_URL"] = "http://url-proxy.com:8080"
        collector = BrowserFallbackCollector(proxy="http://constructor-proxy.com:8080")
        proxies = collector._parse_proxy_list()
        self.assertEqual(proxies[0], "http://list-proxy.com:8080")

        # Test 2: FMI_PROXY_URL is second priority (when FMI_PROXY_LIST not set)
        del os.environ["FMI_PROXY_LIST"]
        collector2 = BrowserFallbackCollector(proxy="http://constructor-proxy.com:8080")
        proxies2 = collector2._parse_proxy_list()
        self.assertEqual(proxies2[0], "http://url-proxy.com:8080")

        # Test 3: Constructor parameter is last resort (when no environment vars)
        del os.environ["FMI_PROXY_URL"]
        collector3 = BrowserFallbackCollector(proxy="http://constructor-proxy.com:8080")
        proxies3 = collector3._parse_proxy_list()
        self.assertEqual(proxies3[0], "http://constructor-proxy.com:8080")


class TestProxyRotation(unittest.TestCase):
    """Test proxy rotation logic."""

    def setUp(self):
        # Clear environment variables
        self._original_env = os.environ.copy()
        if "FMI_PROXY_LIST" in os.environ:
            del os.environ["FMI_PROXY_LIST"]
        if "FMI_PROXY_URL" in os.environ:
            del os.environ["FMI_PROXY_URL"]

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._original_env)

    def test_next_proxy_round_robin(self):
        """Test round-robin proxy selection."""
        os.environ["FMI_PROXY_LIST"] = "http://proxy1.com,http://proxy2.com,http://proxy3.com"
        collector = BrowserFallbackCollector(proxy=None)

        # Test round-robin rotation
        self.assertEqual(collector._next_proxy(), "http://proxy1.com")
        self.assertEqual(collector._proxy_index, 1)
        self.assertEqual(collector._next_proxy(), "http://proxy2.com")
        self.assertEqual(collector._proxy_index, 2)
        self.assertEqual(collector._next_proxy(), "http://proxy3.com")
        self.assertEqual(collector._proxy_index, 0)  # Wrapped around
        self.assertEqual(collector._next_proxy(), "http://proxy1.com")

    def test_next_proxy_single_proxy(self):
        """Test rotation with single proxy (no actual rotation)."""
        collector = BrowserFallbackCollector(proxy="http://single-proxy.com")
        self.assertEqual(collector._next_proxy(), "http://single-proxy.com")
        self.assertEqual(collector._next_proxy(), "http://single-proxy.com")  # Same proxy

    def test_next_proxy_none_when_empty(self):
        """Test that _next_proxy returns None when no proxies configured."""
        collector = BrowserFallbackCollector(proxy=None)
        self.assertIsNone(collector._next_proxy())

    def test_get_proxy_options_basic(self):
        """Test conversion of proxy URL to Playwright options."""
        collector = BrowserFallbackCollector(proxy=None)
        options = collector._get_proxy_options("http://proxy.com:8080")
        self.assertEqual(options["server"], "http://proxy.com:8080")
        self.assertNotIn("username", options)
        self.assertNotIn("password", options)

    def test_get_proxy_options_with_auth(self):
        """Test conversion of authenticated proxy URL."""
        collector = BrowserFallbackCollector(proxy=None)
        options = collector._get_proxy_options("http://user:pass@proxy.com:8080")
        self.assertEqual(options["server"], "http://proxy.com:8080")
        self.assertEqual(options["username"], "user")
        self.assertEqual(options["password"], "pass")

    def test_get_proxy_options_invalid_url(self):
        """Test error handling for invalid proxy URL."""
        collector = BrowserFallbackCollector(proxy=None)
        with self.assertRaises(ValueError):
            collector._get_proxy_options("not-a-url")

    def test_maybe_rotate_proxy_no_rotation(self):
        """Test that rotation doesn't occur when not needed."""
        collector = BrowserFallbackCollector(proxy="http://proxy.com", proxy_rotation_threshold=10)
        collector._request_count = 5
        collector._context = Mock()
        collector._recreate_context = Mock()

        collector._maybe_rotate_proxy()
        collector._recreate_context.assert_not_called()

    def test_maybe_rotate_proxy_with_rotation(self):
        """Test that rotation occurs when threshold is reached."""
        os.environ["FMI_PROXY_LIST"] = "http://proxy1.com,http://proxy2.com"
        collector = BrowserFallbackCollector(proxy=None, proxy_rotation_threshold=5)
        collector._request_count = 5
        collector._context = Mock()
        collector._recreate_context = Mock()

        collector._maybe_rotate_proxy()
        collector._recreate_context.assert_called_once()
        self.assertEqual(collector._request_count, 0)


class TestBrowserContextAdjustments(unittest.TestCase):
    """Test the browser context configuration."""

    @patch("playwright.sync_api.sync_playwright")
    def test_get_launch_args(self, mock_playwright):
        """Test Chromium launch arguments."""
        collector = BrowserFallbackCollector()
        args = collector._get_launch_args()

        # Launch arguments listed in docs/GRAILED_ENGINE.md
        self.assertIn("--disable-blink-features=AutomationControlled", args)
        self.assertIn("--disable-features=IsolateOrigins,site-per-process", args)
        self.assertIn("--disable-dev-shm-usage", args)
        # The sandbox and the same-origin policy stay at Chromium's defaults.
        self.assertNotIn("--disable-web-security", args)
        self.assertNotIn("--no-sandbox", args)

    @patch("playwright.sync_api.sync_playwright")
    def test_stealth_script_content(self, mock_playwright):
        """The init script sets the documented navigator properties."""
        collector = BrowserFallbackCollector()

        # Mock context
        mock_context = Mock()

        # Configure the context directly
        collector._apply_stealth_measures(mock_context)

        # Check that add_init_script was called
        mock_context.add_init_script.assert_called_once()
        script = mock_context.add_init_script.call_args[0][0]

        # Script should contain webdriver property removal
        self.assertIn("Object.defineProperty(navigator, 'webdriver'", script)
        self.assertIn("get: () => undefined", script)

    @patch("playwright.sync_api.sync_playwright")
    def test_playwright_stealth_integration(self, mock_playwright):
        """The optional context plugin is applied when it is installed."""
        collector = BrowserFallbackCollector(enable_stealth=True)
        mock_context = Mock()

        # Create a mock for the plugin entry point
        mock_stealth = Mock()

        # Mock the import inside the method
        with patch.dict("sys.modules", {"playwright_stealth": Mock(stealth_sync=mock_stealth)}):
            # Configure the context
            collector._apply_stealth_measures(mock_context)

            # The plugin is called when available
            mock_stealth.assert_called_once_with(mock_context)

    @patch("playwright.sync_api.sync_playwright")
    def test_playwright_stealth_fallback(self, mock_playwright):
        """The baseline script is still applied when the optional plugin is absent."""
        collector = BrowserFallbackCollector(enable_stealth=True)
        mock_context = Mock()

        # Mock ImportError by removing playwright_stealth from sys.modules
        import sys

        original_stealth = sys.modules.get("playwright_stealth")
        if "playwright_stealth" in sys.modules:
            del sys.modules["playwright_stealth"]

        try:
            # Configuring the context must not fail when the optional plugin is absent
            collector._apply_stealth_measures(mock_context)

            # The baseline script is still applied
            mock_context.add_init_script.assert_called_once()
        finally:
            # Restore original module
            if original_stealth:
                sys.modules["playwright_stealth"] = original_stealth


class TestIntegration(unittest.TestCase):
    """Integration tests for BrowserFallbackCollector."""

    def setUp(self):
        self._original_env = os.environ.copy()
        os.environ.pop("FMI_PROXY_LIST", None)
        os.environ.pop("FMI_PROXY_URL", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._original_env)

    @patch("playwright.sync_api.sync_playwright")
    def test_collector_with_proxy_rotation(self, mock_playwright):
        """Test collector initialization with proxy rotation enabled."""
        os.environ["FMI_PROXY_LIST"] = "http://proxy1.com,http://proxy2.com"

        # Mock Playwright
        mock_browser = Mock()
        mock_context = Mock()
        mock_page = Mock()
        mock_playwright_instance = Mock()
        mock_playwright_instance.chromium.launch.return_value = mock_browser
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        mock_playwright.return_value.start.return_value = mock_playwright_instance

        collector = BrowserFallbackCollector(proxy_rotation_threshold=2, enable_stealth=True)

        # Start collector
        collector.start()

        # The browser is launched once; rotating proxies belong to contexts.
        mock_playwright_instance.chromium.launch.assert_called_once()
        launch_args = mock_playwright_instance.chromium.launch.call_args[1]

        # Launch arguments are passed through
        self.assertIn("args", launch_args)
        args = launch_args["args"]
        self.assertIn("--disable-blink-features=AutomationControlled", args)

        self.assertNotIn("proxy", launch_args)
        context_args = mock_browser.new_context.call_args[1]
        self.assertIn("proxy", context_args)
        proxy_options = context_args["proxy"]
        self.assertEqual(proxy_options["server"], "http://proxy1.com")

    @patch("playwright.sync_api.sync_playwright")
    def test_context_rotation_reuses_connected_browser(self, mock_playwright):
        os.environ["FMI_PROXY_LIST"] = "http://proxy1.com,http://proxy2.com"
        mock_browser = Mock()
        mock_browser.is_connected.return_value = True
        first_context = Mock()
        second_context = Mock()
        mock_browser.new_context.side_effect = [first_context, second_context]
        playwright_instance = Mock()
        playwright_instance.chromium.launch.return_value = mock_browser
        mock_playwright.return_value.start.return_value = playwright_instance
        collector = BrowserFallbackCollector()

        collector.start()
        collector._recreate_context()

        playwright_instance.chromium.launch.assert_called_once()
        self.assertEqual(mock_browser.new_context.call_count, 2)
        self.assertEqual(
            mock_browser.new_context.call_args_list[0].kwargs["proxy"]["server"],
            "http://proxy1.com",
        )
        self.assertEqual(
            mock_browser.new_context.call_args_list[1].kwargs["proxy"]["server"],
            "http://proxy2.com",
        )
        first_context.close.assert_called_once()
        self.assertIs(collector._context, second_context)

    @patch("playwright.sync_api.sync_playwright")
    def test_empty_proxy_list_creates_direct_context(self, mock_playwright):
        mock_browser = Mock()
        mock_context = Mock()
        playwright_instance = Mock()
        playwright_instance.chromium.launch.return_value = mock_browser
        mock_browser.new_context.return_value = mock_context
        mock_playwright.return_value.start.return_value = playwright_instance

        collector = BrowserFallbackCollector()
        collector.start()

        self.assertNotIn("proxy", mock_browser.new_context.call_args.kwargs)
        self.assertIs(collector._context, mock_context)

    def test_failed_context_recreation_preserves_existing_state(self):
        os.environ["FMI_PROXY_LIST"] = "http://proxy1.com,http://proxy2.com"
        collector = BrowserFallbackCollector()
        old_browser = Mock()
        old_browser.is_connected.return_value = True
        old_context = Mock()
        old_playwright = Mock()
        collector._browser = old_browser
        collector._context = old_context
        collector._playwright = old_playwright
        collector._proxy_index = 1
        old_browser.new_context.side_effect = RuntimeError("context failed")

        with self.assertRaisesRegex(RuntimeError, "context failed"):
            collector._recreate_context()

        self.assertIs(collector._browser, old_browser)
        self.assertIs(collector._context, old_context)
        self.assertIs(collector._playwright, old_playwright)
        self.assertEqual(collector._proxy_index, 1)
        old_context.close.assert_not_called()

    @patch("playwright.sync_api.sync_playwright")
    def test_failed_disconnected_browser_relaunch_clears_stale_state(self, mock_playwright):
        collector = BrowserFallbackCollector()
        old_browser = Mock()
        old_browser.is_connected.return_value = False
        old_context = Mock()
        old_playwright = Mock()
        collector._browser = old_browser
        collector._context = old_context
        collector._playwright = old_playwright
        replacement_playwright = Mock()
        replacement_browser = Mock()
        replacement_playwright.chromium.launch.return_value = replacement_browser
        replacement_browser.new_context.side_effect = RuntimeError("context failed")
        mock_playwright.return_value.start.return_value = replacement_playwright

        with self.assertRaisesRegex(RuntimeError, "context failed"):
            collector._recreate_context()

        self.assertIsNone(collector._browser)
        self.assertIsNone(collector._context)
        self.assertIsNone(collector._playwright)
        old_context.close.assert_called_once()
        old_browser.close.assert_called_once()
        old_playwright.stop.assert_called_once()
        replacement_browser.close.assert_called_once()
        replacement_playwright.stop.assert_called_once()

    def test_bulk_collect_relies_on_new_page_rotation(self):
        collector = BrowserFallbackCollector(delay_seconds=0)
        # extract_page_data is the hook bulk_collect drives; the old name
        # extract_listing_data survives only as a Grailed-subclass alias
        # and mocking it here exercises nothing.
        collector.extract_page_data = Mock(side_effect=[{"id": 1}, {"id": 2}, {"id": 3}])
        collector._recreate_context = Mock()

        self.assertEqual(
            list(collector.bulk_collect(["one", "two", "three"])),
            [{"id": 1}, {"id": 2}, {"id": 3}],
        )
        collector._recreate_context.assert_not_called()


if __name__ == "__main__":
    unittest.main()
