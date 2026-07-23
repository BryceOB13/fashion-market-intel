"""Tests for deterministic browser capture (steps 2 through 7).

Most tests run without Playwright. The click-through integration tests
launch a local browser when the host permits it.
"""

import os

import pytest

from fmi.capture.browser import (
    BASELINE_PROFILE,
    DeterministicContext,
    PageClass,
    classify_page,
)


def test_baseline_profile_matches_workbook_step_3():
    assert BASELINE_PROFILE["browser_engine"] == "chromium"
    assert BASELINE_PROFILE["viewport_width"] == 1440
    assert BASELINE_PROFILE["viewport_height"] == 1200
    assert BASELINE_PROFILE["device_scale_factor"] == 1
    assert BASELINE_PROFILE["locale"] == "en-US"
    assert BASELINE_PROFILE["timezone_id"] == "America/New_York"
    assert BASELINE_PROFILE["color_scheme"] == "light"
    assert "profile_name" in BASELINE_PROFILE


def test_content_page_classified_as_content():
    html = "<html><head><title>Rick Owens jacket</title></head><body>Listing</body></html>"
    assert classify_page(200, html, "Rick Owens jacket") is PageClass.CONTENT


def test_403_is_challenge_not_content():
    assert classify_page(403, "<html>denied</html>") is PageClass.CHALLENGE


def test_429_is_challenge():
    assert classify_page(429, "") is PageClass.CHALLENGE


def test_challenge_markers_detected_at_200():
    html = "<html><head><title>Just a moment...</title></head><body></body></html>"
    assert classify_page(200, html, "Just a moment...") is PageClass.CHALLENGE


def test_captcha_interstitial_detected():
    html = "<html><body>Please complete the CAPTCHA to continue</body></html>"
    assert classify_page(200, html) is PageClass.CHALLENGE


def test_marker_deep_in_body_does_not_poison_content():
    filler = "listing text " * 1000
    html = f"<html><body>{filler} vintage captcha t-shirt print</body></html>"
    assert classify_page(200, html, "Vintage tee") is PageClass.CONTENT


def test_5xx_and_404_are_errors():
    assert classify_page(500, "") is PageClass.ERROR
    assert classify_page(404, "") is PageClass.ERROR


def test_missing_status_is_error():
    assert classify_page(None, "") is PageClass.ERROR


def test_context_defaults_are_clean_and_anonymous():
    context = DeterministicContext()
    assert context.storage_state is None
    assert context.authenticated is False
    assert context.profile == BASELINE_PROFILE


def test_runtime_metadata_requires_start():
    context = DeterministicContext()
    with pytest.raises(RuntimeError):
        context.runtime_metadata()


def test_capture_page_requires_start():
    context = DeterministicContext()
    with pytest.raises(RuntimeError):
        context.capture_page("https://example.com", "body")


def test_playwright_import_smoke():
    """Playwright extra is importable and exposes the sync API we use."""
    playwright = pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright  # noqa: F401

    assert playwright is not None


def test_open_page_requires_start():
    context = DeterministicContext()
    with pytest.raises(RuntimeError):
        context.open_page("https://example.com", "body")


class _LocalSite:
    """A tiny local HTTP server for click-through tests (real Response
    objects and real navigation semantics, unlike file://)."""

    def __init__(self, tmp_path):
        import http.server
        import threading

        handler = lambda *a, **kw: http.server.SimpleHTTPRequestHandler(  # noqa: E731
            *a, directory=str(tmp_path), **kw
        )
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=5)


def _start_browser_or_skip_host_restriction(context):
    """Start the browser, or skip with a stated reason when it cannot run here.

    Skips when FMI_SKIP_BROWSER_TESTS is set, when the Chromium binary is not
    installed (``uv run playwright install chromium``), or when the host
    forbids Chromium process registration. Anything else is a real failure.
    """
    if os.environ.get("FMI_SKIP_BROWSER_TESTS"):
        pytest.skip("FMI_SKIP_BROWSER_TESTS is set")
    try:
        context.start()
    except Exception as exc:
        context.close()
        message = str(exc)
        if "Executable doesn't exist" in message:
            pytest.skip(
                "Chromium binary not installed; run `uv run playwright install chromium`"
            )
        if "MachPortRendezvous" in message and "Permission denied" in message:
            pytest.skip("host sandbox does not permit Chromium Mach-port registration")
        raise


def test_click_through_and_go_back_use_a_real_referrer_chain(tmp_path):
    """A real click preserves the navigation graph (step 5), unlike a
    fresh page.goto to an isolated URL: the second page's request must
    carry a Referer header pointing at the hub page. Serves over real
    HTTP (not file://) so both navigations produce a real Response,
    matching production https:// behavior.
    """
    pytest.importorskip("playwright")

    hub = tmp_path / "hub.html"
    hub.write_text(
        '<html><body><h1>Hub</h1><a id="card" href="/item.html">Item</a></body></html>'
    )
    item = tmp_path / "item.html"
    item.write_text('<html><body><h1 id="ready">Item page</h1></body></html>')

    site = _LocalSite(tmp_path)
    context = DeterministicContext(headless=True)
    _start_browser_or_skip_host_restriction(context)
    try:
        page, hub_capture = context.open_page(f"{site.base}/hub.html", "body")
        try:
            assert hub_capture.ok
            referer_headers = []
            page.on(
                "request",
                lambda req: referer_headers.append(req.headers.get("referer"))
                if "item.html" in req.url
                else None,
            )
            item_capture = context.click_through(page, "item.html", "#ready")
            assert item_capture.ok
            assert item_capture.http_status == 200
            assert "item.html" in (item_capture.final_url or "")
            assert any(h for h in referer_headers if h and "hub.html" in h)

            context.go_back(page)
            assert "hub.html" in page.url
        finally:
            page.close()
    finally:
        context.close()
        site.close()


def test_click_through_follows_target_blank_links_without_navigating_hub(tmp_path):
    """Live-observed on Grailed listing cards: target="_blank" opens a new
    tab instead of navigating the current page. click_through must catch
    that tab, capture from it, close it, and leave the hub page's own URL
    unchanged so the caller can click the next card without a go_back.
    """
    pytest.importorskip("playwright")

    hub = tmp_path / "hub.html"
    hub.write_text(
        '<html><body><h1>Hub</h1>'
        '<a id="card" href="/item.html" target="_blank" rel="noreferrer">Item</a>'
        "</body></html>"
    )
    item = tmp_path / "item.html"
    item.write_text('<html><body><h1 id="ready">Item page</h1></body></html>')

    site = _LocalSite(tmp_path)
    context = DeterministicContext(headless=True)
    _start_browser_or_skip_host_restriction(context)
    try:
        page, hub_capture = context.open_page(f"{site.base}/hub.html", "body")
        try:
            assert hub_capture.ok
            hub_url = page.url

            item_capture = context.click_through(page, "item.html", "#ready")
            assert item_capture.ok
            assert "item.html" in (item_capture.final_url or "")
            assert "Item page" in item_capture.html

            # The hub page itself never navigated; ready for the next click.
            assert page.url == hub_url
            assert len(context._context.pages) == 1
        finally:
            page.close()
    finally:
        context.close()
        site.close()
