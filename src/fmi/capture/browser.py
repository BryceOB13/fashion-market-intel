"""Deterministic Playwright page capture.

Implements Collection Standard steps 2 through 7:

- Step 2 (Pinned runtime): record playwright_version, browser_engine
  and the exact browser build on every page-capture run.
- Step 3 (Deterministic context): fixed Chromium, 1440x1200 viewport,
  deviceScaleFactor 1, en-US locale, America/New_York timezone, light
  color scheme, default browser UA. Change only through a versioned
  profile.
- Step 4 (Identity and session): clean anonymous context by default;
  authorized storage state is separately managed and never embedded.
- Step 5 (Navigation): navigate only to configured URLs; save requested
  URL, final URL, status and canonical link; record challenge and error
  pages as failed observations, never as content.
- Step 6 (Wait policy): DOMContentLoaded plus a source-specific stable
  content selector plus a short bounded quiet period; never rely on
  networkidle alone.
- Step 7 (Lazy content): deterministic bounded scrolling, then return
  to top before the full-page screenshot; log when the page never
  stabilizes.

Playwright is an optional extra; it is imported lazily inside methods
so plain "import fmi.capture.browser" never fails.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

__all__ = [
    "BASELINE_PROFILE",
    "CHALLENGE_MARKERS",
    "DeterministicContext",
    "PageCapture",
    "PageClass",
    "classify_page",
]

# Step 3 recommended baseline from the Collection Standard sheet.
# Change only through a new, versioned profile dict.
BASELINE_PROFILE: dict[str, Any] = {
    "profile_name": "baseline-v1",
    "browser_engine": "chromium",
    "viewport_width": 1440,
    "viewport_height": 1200,
    "device_scale_factor": 1,
    "locale": "en-US",
    "timezone_id": "America/New_York",
    "color_scheme": "light",
}

# Step 5: markers of challenge or interstitial pages. Scanned
# case-insensitively in the page title and the head of the HTML only,
# to avoid false positives from listing text deep in the body.
CHALLENGE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "verify you are human",
    "verify you are a human",
    "are you a robot",
    "access denied",
    "attention required",
    "pardon our interruption",
    "request blocked",
    "captcha",
    "cf-chl",
    "press & hold",
    "unusual traffic",
)

_MARKER_SCAN_CHARS = 4000

# Statuses that indicate an access control or challenge rather than a
# missing or broken page (step 5 and step 12 stop conditions).
_CHALLENGE_STATUSES = frozenset({401, 403, 407, 429})


class PageClass(str, Enum):
    """Step 5 classification of a rendered page."""

    CONTENT = "content"
    CHALLENGE = "challenge"
    ERROR = "error"


def classify_page(http_status: int | None, html: str = "", title: str = "") -> PageClass:
    """Classify a response as content, challenge or error (step 5).

    Access failures are failed observations; an error or challenge page
    must never be misclassified as content. Marker scanning is limited
    to the title and the first part of the HTML.

    The markers are scanned at EVERY status, before any status-based
    verdict except the challenge statuses themselves. A CDN interstitial
    is routinely served with a 5xx (the familiar "Just a
    moment..." page arrives as 503) or with a 404, and status alone would call
    those an error. The distinction is not cosmetic: a challenge is a
    stop condition for the route (step 12), recorded blocked and not
    handed out again, while an error is transient and is retried on the
    backoff curve. Misreading a block as an error is what turns a refusal
    into a retry loop.
    """
    if http_status in _CHALLENGE_STATUSES:
        return PageClass.CHALLENGE
    haystack = f"{title}\n{html[:_MARKER_SCAN_CHARS]}".lower()
    for marker in CHALLENGE_MARKERS:
        if marker in haystack:
            return PageClass.CHALLENGE
    if http_status is None:
        return PageClass.ERROR
    if http_status >= 400:
        return PageClass.ERROR
    return PageClass.CONTENT


@dataclass
class PageCapture:
    """Result of one deterministic page capture (steps 5 through 7).

    ok is True only for content pages; challenge and error pages are
    failed observations whose artifacts are kept as evidence but must
    not be parsed as content (step 5).
    """

    requested_url: str
    final_url: str | None = None
    http_status: int | None = None
    canonical_url: str | None = None
    html: str | None = None
    visible_text: str | None = None
    screenshot: bytes | None = None
    observed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    page_class: PageClass = PageClass.ERROR
    ok: bool = False
    stabilized: bool = True
    failure_reason: str | None = None


class DeterministicContext:
    """Pinned, deterministic browser context (steps 2, 3 and 4).

    Uses the workbook baseline profile: Chromium, 1440x1200 viewport,
    deviceScaleFactor 1, en-US, America/New_York, light color scheme
    and the default browser UA. The context is clean and anonymous by
    default (step 4); authorized storage state may be passed in from
    separately managed storage and is never persisted here.
    """

    def __init__(
        self,
        headless: bool = True,
        profile: dict[str, Any] | None = None,
        storage_state: Any | None = None,
    ) -> None:
        self.profile = dict(BASELINE_PROFILE if profile is None else profile)
        self.headless = headless
        self.storage_state = storage_state
        self.authenticated = storage_state is not None
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self.playwright_version: str | None = None
        self.browser_engine: str | None = None
        self.browser_version: str | None = None

    def __enter__(self) -> "DeterministicContext":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    def start(self) -> "DeterministicContext":
        """Launch the pinned browser and open the deterministic context.

        Step 2 (Pinned runtime): captures the Playwright package
        version, the browser engine and the exact installed browser
        build for the run record. Step 3: applies the fixed context
        settings. Step 4: no storage state unless explicitly provided.
        """
        from importlib.metadata import version as pkg_version

        from playwright.sync_api import sync_playwright

        engine = self.profile["browser_engine"]
        try:
            self._playwright = sync_playwright().start()
            launcher = getattr(self._playwright, engine)
            self._browser = launcher.launch(headless=self.headless)
            context_kwargs: dict[str, Any] = {
                "viewport": {
                    "width": self.profile["viewport_width"],
                    "height": self.profile["viewport_height"],
                },
                "device_scale_factor": self.profile["device_scale_factor"],
                "locale": self.profile["locale"],
                "timezone_id": self.profile["timezone_id"],
                "color_scheme": self.profile["color_scheme"],
                # Default browser UA on purpose (step 3).
            }
            if self.storage_state is not None:
                context_kwargs["storage_state"] = self.storage_state
            self._context = self._browser.new_context(**context_kwargs)
            self.playwright_version = pkg_version("playwright")
            self.browser_engine = engine
            self.browser_version = self._browser.version
        except Exception:
            self.close()
            raise
        return self

    def close(self) -> None:
        """Close context, browser and the Playwright driver."""
        for closer in (self._context, self._browser):
            try:
                if closer is not None:
                    closer.close()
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

    def runtime_metadata(self) -> dict[str, Any]:
        """Pinned runtime and context fields for envelope.new_run (step 2).

        Returns exactly the keyword arguments that
        fmi.capture.envelope.new_run requires for playwright_page runs.
        The step 4 identity record (profile name, authentication flag)
        is NOT here, because new_run takes no such arguments and
        capture_runs has no such columns; it belongs in the run's
        query_manifest and is produced by identity_record().
        """
        if self.browser_version is None:
            raise RuntimeError("DeterministicContext.start() must run before runtime_metadata().")
        return {
            "playwright_version": self.playwright_version,
            "browser_engine": self.browser_engine,
            "browser_version": self.browser_version,
            "locale": self.profile["locale"],
            "timezone_id": self.profile["timezone_id"],
            "viewport_width": self.profile["viewport_width"],
            "viewport_height": self.profile["viewport_height"],
        }

    def identity_record(self) -> dict[str, Any]:
        """Step 4 identity fields for the run's query_manifest.

        Step 4's acceptance evidence is "record profile name and whether
        authentication was used". capture_runs has no column for either
        (the Unified Schema sheet defines no profile field and this module
        must not invent one), so the carrier is query_manifest_json.
        These keys match the ones fmi.capture.hitl puts in its own
        manifest, so an automated run and a human handover are auditable
        the same way.
        """
        return {
            "profile_name": self.profile.get("profile_name"),
            "authenticated": bool(self.authenticated),
        }

    def capture_page(
        self,
        url: str,
        stable_selector: str,
        max_scrolls: int = 8,
        quiet_ms: int = 750,
        timeout_ms: int = 30000,
        scroll_step_px: int = 1200,
        quiet_checks: int = 3,
    ) -> PageCapture:
        """Capture one configured URL deterministically (steps 5, 6, 7).

        Wait policy (step 6): DOMContentLoaded, then the source-specific
        stable content selector, then a short bounded quiet period that
        compares content hashes; networkidle is never used. Lazy content
        (step 7): bounded deterministic scrolling, then return to top
        before the full-page screenshot; stabilized is False when the
        page keeps growing past the scroll budget. Navigation record
        (step 5): requested URL, final URL, HTTP status and canonical
        link are always saved, and challenge or error pages come back as
        failed observations, never as content.
        """
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        if self._context is None:
            raise RuntimeError("DeterministicContext.start() must run before capture_page().")

        capture = PageCapture(requested_url=url)
        page = self._context.new_page()
        try:
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            except (PlaywrightTimeoutError, PlaywrightError) as exc:
                capture.final_url = page.url
                capture.failure_reason = f"navigation failed: {exc}"
                capture.page_class = PageClass.ERROR
                capture.observed_at = datetime.now(timezone.utc)
                return capture
            capture.http_status = response.status if response is not None else None
            return self._finish_capture(
                page, capture, stable_selector, max_scrolls, quiet_ms, timeout_ms,
                scroll_step_px, quiet_checks,
            )
        finally:
            page.close()

    def open_page(
        self,
        url: str,
        stable_selector: str,
        max_scrolls: int = 8,
        quiet_ms: int = 750,
        timeout_ms: int = 30000,
        scroll_step_px: int = 1200,
        quiet_checks: int = 3,
    ) -> "tuple[Any, PageCapture]":
        """Like capture_page, but keeps the page open for click_through.

        Used to start a browsing session at a hub page (a designer or
        search page) whose links will be followed by real clicks rather
        than fresh unreferenced navigations (step 5: a real visitor's
        session has a referrer chain, not isolated direct URL hits).
        Callers must close the returned page themselves once the session
        ends.
        """
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        if self._context is None:
            raise RuntimeError("DeterministicContext.start() must run before open_page().")

        capture = PageCapture(requested_url=url)
        page = self._context.new_page()
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        except (PlaywrightTimeoutError, PlaywrightError) as exc:
            capture.final_url = page.url
            capture.failure_reason = f"navigation failed: {exc}"
            capture.page_class = PageClass.ERROR
            capture.observed_at = datetime.now(timezone.utc)
            return page, capture
        capture.http_status = response.status if response is not None else None
        result = self._finish_capture(
            page, capture, stable_selector, max_scrolls, quiet_ms, timeout_ms,
            scroll_step_px, quiet_checks,
        )
        return page, result

    def click_through(
        self,
        page: Any,
        href_contains: str,
        stable_selector: str,
        max_scrolls: int = 8,
        quiet_ms: int = 750,
        timeout_ms: int = 30000,
        scroll_step_px: int = 1200,
        quiet_checks: int = 3,
    ) -> PageCapture:
        """Navigate by clicking a rendered link on the current page.

        A real browser click sets a Referer header from the current page
        and produces the navigation graph a real visitor's session has,
        unlike a fresh page.goto to an isolated URL (step 5). Raises
        RuntimeError when no matching link is found on the current page,
        since that is a caller bug, not a capture outcome.

        Links carrying target="_blank" (live-observed on Grailed listing
        cards) open a new tab instead of navigating the current page; a
        same-page expect_navigation would wait forever for a navigation
        that never happens on `page`. That case is detected from the
        link's own target attribute and handled by waiting for the new
        tab, capturing from it, and closing it, leaving the original
        page (the hub) exactly where it was, ready for the next click.
        """
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        locator = page.locator(f'a[href*="{href_contains}"]').first
        if locator.count() == 0:
            raise RuntimeError(f"click_through: no link containing {href_contains!r} on the current page.")

        requested_url = locator.get_attribute("href") or href_contains
        opens_new_tab = (locator.get_attribute("target") or "").lower() == "_blank"
        capture = PageCapture(requested_url=requested_url)
        try:
            locator.scroll_into_view_if_needed(timeout=timeout_ms)
            if opens_new_tab:
                with self._context.expect_page(timeout=timeout_ms) as new_page_info:
                    locator.click(timeout=timeout_ms)
                new_page = new_page_info.value
                new_page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
                # Read the status from the Navigation Timing API rather
                # than an "on response" listener: the new tab's
                # navigation can already be underway (or finished) by
                # the time expect_page() returns its handle, so a
                # response listener attached afterward can race and miss
                # the event. responseStatus is a stored property read
                # after load, not an event to catch in a timing window.
                status = new_page.evaluate(
                    "() => { const e = performance.getEntriesByType('navigation')[0];"
                    " return e && 'responseStatus' in e && e.responseStatus > 0"
                    " ? e.responseStatus : null; }"
                )
                target_page = new_page
            else:
                with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout_ms) as nav_info:
                    locator.click(timeout=timeout_ms)
                response = nav_info.value
                status = response.status if response is not None else None
                target_page = page
                new_page = None
        except (PlaywrightTimeoutError, PlaywrightError) as exc:
            capture.final_url = page.url
            capture.failure_reason = f"click navigation failed: {exc}"
            capture.page_class = PageClass.ERROR
            capture.observed_at = datetime.now(timezone.utc)
            return capture
        # file:// and other non-HTTP navigations, and browsers without the
        # responseStatus timing entry, have no observable status; only
        # classify on status when one is actually available.
        capture.http_status = status
        try:
            return self._finish_capture(
                target_page, capture, stable_selector, max_scrolls, quiet_ms, timeout_ms,
                scroll_step_px, quiet_checks,
            )
        finally:
            if new_page is not None:
                new_page.close()

    @staticmethod
    def go_back(page: Any, timeout_ms: int = 30000) -> None:
        """Navigate back to the hub page, ready for the next click_through."""
        page.go_back(wait_until="domcontentloaded", timeout=timeout_ms)

    def _finish_capture(
        self,
        page: Any,
        capture: PageCapture,
        stable_selector: str,
        max_scrolls: int,
        quiet_ms: int,
        timeout_ms: int,
        scroll_step_px: int,
        quiet_checks: int,
    ) -> PageCapture:
        """Shared wait/scroll/extract/classify logic (steps 5, 6 and 7).

        Runs once the page has already navigated (via goto or a real
        click) and a response, when observable, has been recorded on
        capture.http_status.
        """
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        selector_found = True
        try:
            page.wait_for_selector(stable_selector, timeout=timeout_ms)
        except PlaywrightTimeoutError:
            selector_found = False

        self._quiet_wait(page, quiet_ms, quiet_checks)
        capture.stabilized = self._bounded_scroll(page, max_scrolls, scroll_step_px, quiet_ms)

        # Return to top before the full-page screenshot (step 7).
        page.evaluate("() => window.scrollTo(0, 0)")
        page.wait_for_timeout(quiet_ms)

        capture.final_url = page.url
        capture.canonical_url = page.evaluate(
            "() => { const l = document.querySelector('link[rel=\"canonical\"]');"
            " return l ? l.href : null; }"
        )
        capture.html = page.content()
        capture.visible_text = page.evaluate("() => document.body ? document.body.innerText : ''")
        capture.screenshot = page.screenshot(full_page=True)
        capture.observed_at = datetime.now(timezone.utc)

        title = page.title()
        capture.page_class = classify_page(capture.http_status, capture.html or "", title)
        if capture.page_class is PageClass.CONTENT and not selector_found:
            capture.page_class = PageClass.ERROR
            capture.failure_reason = f"stable selector {stable_selector!r} never appeared"
        elif capture.page_class is not PageClass.CONTENT:
            capture.failure_reason = (
                f"{capture.page_class.value} page (http_status={capture.http_status})"
            )
        capture.ok = capture.page_class is PageClass.CONTENT
        return capture

    @staticmethod
    def _quiet_wait(page: Any, quiet_ms: int, quiet_checks: int) -> bool:
        """Short bounded quiet period comparing content hashes (step 6)."""
        previous: str | None = None
        for _ in range(max(1, quiet_checks)):
            page.wait_for_timeout(quiet_ms)
            current = hashlib.sha256(page.content().encode("utf-8")).hexdigest()
            if current == previous:
                return True
            previous = current
        return False

    @staticmethod
    def _bounded_scroll(page: Any, max_scrolls: int, scroll_step_px: int, quiet_ms: int) -> bool:
        """Deterministic bounded scrolling for lazy content (step 7).

        Returns False when the bottom is never reached within the scroll
        budget, which callers should log as a page that never
        stabilized.
        """
        for _ in range(max(0, max_scrolls)):
            at_bottom = page.evaluate(
                "() => (window.scrollY + window.innerHeight) >= "
                "(document.body ? document.body.scrollHeight : 0) - 2"
            )
            if at_bottom:
                return True
            page.evaluate(f"() => window.scrollBy(0, {int(scroll_step_px)})")
            page.wait_for_timeout(quiet_ms)
        return bool(
            page.evaluate(
                "() => (window.scrollY + window.innerHeight) >= "
                "(document.body ? document.body.scrollHeight : 0) - 2"
            )
        )
