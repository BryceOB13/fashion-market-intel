from __future__ import annotations

import re
from urllib.parse import urlparse, urlunparse

ALLOWED_HOSTS = {"grailed.com", "www.grailed.com"}
LISTING_PATH = re.compile(r"^/listings/(\d+)(?:-|/|$)")


def validate_grailed_listing_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    if parsed.scheme != "https":
        raise ValueError("Only HTTPS Grailed URLs are accepted.")
    if (parsed.hostname or "").lower() not in ALLOWED_HOSTS:
        raise ValueError("URL host must be grailed.com or www.grailed.com.")
    if not LISTING_PATH.match(parsed.path):
        raise ValueError("URL must point to a Grailed /listings/{id} page.")

    return urlunparse(parsed._replace(fragment=""))


def listing_id_from_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    match = LISTING_PATH.match(urlparse(raw_url).path)
    return match.group(1) if match else None
