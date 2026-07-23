"""Tests for the scope gate (Collection Standard step 1)."""

import pytest

from fmi.capture.scope_gate import ScopeError, classify_url
from fmi.vocab.controlled_values import AccessBasis


def test_default_deny_empty_registry():
    with pytest.raises(ScopeError):
        classify_url("https://www.grailed.com/listings/94381164", {})


def test_default_deny_unregistered_domain():
    registry = {"grailed.com": AccessBasis.PUBLIC_PAGE_PERMITTED}
    with pytest.raises(ScopeError) as excinfo:
        classify_url("https://www.example.org/page", registry)
    assert "default deny" in str(excinfo.value)


def test_exact_host_match():
    registry = {"developer.ebay.com": AccessBasis.OFFICIAL_API}
    basis = classify_url("https://developer.ebay.com/api-docs/buy", registry)
    assert basis is AccessBasis.OFFICIAL_API


def test_bare_domain_matches_subdomain():
    registry = {"grailed.com": "public_page_permitted"}
    assert (
        classify_url("https://www.grailed.com/listings/1", registry)
        is AccessBasis.PUBLIC_PAGE_PERMITTED
    )
    assert (
        classify_url("https://grailed.com/listings/1", registry)
        is AccessBasis.PUBLIC_PAGE_PERMITTED
    )


def test_wildcard_matches_subdomains_only():
    registry = {"*.vestiairecollective.com": AccessBasis.PUBLIC_PAGE_PERMITTED}
    assert (
        classify_url("https://us.vestiairecollective.com/women-clothing/x.shtml", registry)
        is AccessBasis.PUBLIC_PAGE_PERMITTED
    )
    with pytest.raises(ScopeError):
        classify_url("https://vestiairecollective.com/", registry)


def test_most_specific_pattern_wins():
    registry = {
        "ebay.com": AccessBasis.PUBLIC_PAGE_PERMITTED,
        "developer.ebay.com": AccessBasis.OFFICIAL_API,
    }
    assert classify_url("https://developer.ebay.com/docs", registry) is AccessBasis.OFFICIAL_API
    assert (
        classify_url("https://www.ebay.com/itm/123", registry)
        is AccessBasis.PUBLIC_PAGE_PERMITTED
    )


def test_scheme_prefix_pattern_for_local_sources():
    registry = {"local://reddit_archive": AccessBasis.LOCAL_OWNED}
    assert classify_url("local://reddit_archive", registry) is AccessBasis.LOCAL_OWNED
    assert classify_url("local://reddit_archive/2019/posts", registry) is AccessBasis.LOCAL_OWNED
    with pytest.raises(ScopeError):
        classify_url("local://other_dataset", registry)


def test_non_web_scheme_denied_without_scheme_pattern():
    registry = {"grailed.com": AccessBasis.PUBLIC_PAGE_PERMITTED}
    with pytest.raises(ScopeError):
        classify_url("file:///etc/passwd", registry)


def test_archive_basis():
    registry = {"web.archive.org": AccessBasis.ARCHIVE}
    assert classify_url("https://web.archive.org/web/2019/https://x.com", registry) is (
        AccessBasis.ARCHIVE
    )


def test_invalid_basis_value_in_registry_raises():
    registry = {"grailed.com": "scrape_anyway"}
    with pytest.raises(ScopeError) as excinfo:
        classify_url("https://www.grailed.com/listings/1", registry)
    assert "invalid access basis" in str(excinfo.value)


def test_empty_url_denied():
    with pytest.raises(ScopeError):
        classify_url("", {"grailed.com": AccessBasis.PUBLIC_PAGE_PERMITTED})


def test_host_matching_is_case_insensitive_and_ignores_port():
    registry = {"grailed.com": AccessBasis.PUBLIC_PAGE_PERMITTED}
    assert (
        classify_url("https://WWW.GRAILED.COM:443/listings/1", registry)
        is AccessBasis.PUBLIC_PAGE_PERMITTED
    )


def test_lookalike_domain_not_matched_by_suffix():
    registry = {"grailed.com": AccessBasis.PUBLIC_PAGE_PERMITTED}
    with pytest.raises(ScopeError):
        classify_url("https://notgrailed.com/listings/1", registry)
