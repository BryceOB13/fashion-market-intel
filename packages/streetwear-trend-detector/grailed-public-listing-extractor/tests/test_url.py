from __future__ import annotations

import pytest

from grailed_extractor.url import validate_grailed_listing_url


def test_accepts_only_grailed_listing_urls() -> None:
    assert (
        validate_grailed_listing_url(
            "https://www.grailed.com/listings/100000001-example#photos"
        )
        == "https://www.grailed.com/listings/100000001-example"
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://www.grailed.com/listings/123-example",
        "https://example.com/listings/123-example",
        "https://www.grailed.com/sold",
        "file:///etc/passwd",
    ],
)
def test_rejects_non_listing_urls(url: str) -> None:
    with pytest.raises(ValueError):
        validate_grailed_listing_url(url)
