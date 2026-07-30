from __future__ import annotations

import re
import time
from dataclasses import dataclass

from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from .url import validate_grailed_listing_url


class PublicPageBlockedError(RuntimeError):
    """Raised when Grailed serves a challenge instead of a listing."""


@dataclass(frozen=True)
class FetchedPage:
    html: str
    final_url: str


BLOCK_PATTERNS = (
    re.compile(r"attention required", re.I),
    re.compile(r"just a moment", re.I),
    re.compile(r"verify (?:that )?you are human", re.I),
    re.compile(r"access denied", re.I),
    re.compile(r"cloudflare ray id", re.I),
    re.compile(r"security challenge", re.I),
)


def fetch_public_page(
    raw_url: str,
    *,
    timeout_seconds: float = 30,
    render_wait_seconds: float = 1.5,
) -> FetchedPage:
    """Load one logged-out public listing using an ordinary Selenium session.

    Selenium Manager resolves the locally compatible Chrome/ChromeDriver setup.
    No cookies, profiles, proxies, user-agent overrides, fingerprint changes, or
    challenge-solving behavior are supplied.
    """

    url = validate_grailed_listing_url(raw_url)
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be greater than zero.")
    render_wait_seconds = min(max(render_wait_seconds, 0), 5)

    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    options.add_argument("--window-size=1440,1200")
    options.add_argument("--lang=en-US")
    options.add_argument("--incognito")

    driver = webdriver.Chrome(options=options)
    try:
        driver.set_page_load_timeout(timeout_seconds)
        driver.get(url)

        try:
            WebDriverWait(driver, min(timeout_seconds, 5)).until(
                lambda current: current.find_element(By.TAG_NAME, "body")
            )
        except TimeoutException:
            pass

        if render_wait_seconds:
            time.sleep(render_wait_seconds)

        title = driver.title or ""
        body_text = ""
        try:
            body_text = driver.find_element(By.TAG_NAME, "body").text
        except Exception:
            # page_source is still inspected below and may be useful.
            pass

        challenge_text = f"{title}\n{body_text[:5000]}"
        if any(pattern.search(challenge_text) for pattern in BLOCK_PATTERNS):
            raise PublicPageBlockedError(
                "Grailed returned an access challenge instead of the public "
                "listing. Save the logged-out rendered HTML manually and run "
                "the CLI with --html."
            )

        final_url = validate_grailed_listing_url(driver.current_url)
        return FetchedPage(html=driver.page_source, final_url=final_url)
    finally:
        driver.quit()
