"""Scope gate for capture runs.

Implements Collection Standard step 1 (Scope gate): before navigation,
classify the source URL as official API, authorized export or account,
permitted public page, archive, or local data. The registry is a
human-reviewed policy artifact; anything not listed is denied by
default, so no capture may start without an allowed access basis.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from fmi.vocab.controlled_values import AccessBasis

__all__ = ["DEFAULT_SCOPE_REGISTRY", "ScopeError", "classify_url"]

# Registry values map to capture_runs.access_basis controlled values.
# Keys are domain patterns:
#   "example.com"        matches the exact host and any subdomain.
#   "*.example.com"      matches subdomains only, never the bare host.
#   "api.example.com"    exact-host patterns win over suffix patterns.
#   "local://archive"    patterns containing "://" are URL prefixes and
#                        are the only way to allow non-web schemes.
Registry = dict[str, "AccessBasis | str"]

# Shared, reviewed registry for capture clients. Callers may still pass a
# narrower registry when a workflow intentionally limits its own scope.
DEFAULT_SCOPE_REGISTRY: Registry = {
    "grailed.com": AccessBasis.PUBLIC_PAGE_PERMITTED,
    "goat.com": AccessBasis.PUBLIC_PAGE_PERMITTED,
    "depop.com": AccessBasis.PUBLIC_PAGE_PERMITTED,
    "algolia.net": AccessBasis.PUBLIC_PAGE_PERMITTED,
    # Poshmark: robots.txt (read 2026-07-26, re-read 2026-08-05) ALLOWS
    # /brand/*, which is the only path fmi.capture.bulk.poshmark_bulk ever
    # requests. It disallows /search, /listings, /api, /mapp and the
    # per-listing action paths; none of those are reachable from the brand
    # hub harvester. The permission is therefore path-scoped in practice
    # even though the registry key is host-scoped -- the harvester, not the
    # gate, is what keeps the route on /brand/<slug>.
    "poshmark.com": AccessBasis.PUBLIC_PAGE_PERMITTED,
    # Vinted: European peer-to-peer fashion marketplace
    "vinted.com": AccessBasis.PUBLIC_PAGE_PERMITTED,
    "vinted.fr": AccessBasis.PUBLIC_PAGE_PERMITTED,
    "vinted.de": AccessBasis.PUBLIC_PAGE_PERMITTED,
    "vinted.nl": AccessBasis.PUBLIC_PAGE_PERMITTED,
    # Mercari: Japanese peer-to-peer marketplace with fashion presence
    "mercari.com": AccessBasis.PUBLIC_PAGE_PERMITTED,
    "mercari.jp": AccessBasis.PUBLIC_PAGE_PERMITTED,
    "jp.mercari.com": AccessBasis.PUBLIC_PAGE_PERMITTED,
    # ssense.com: reviewed and not registered (2026-08-05). There is no
    # automated origin route and the archive route is retired. Re-add only
    # with the affiliate product feed, under authorized_export -- a feed
    # entry here as public_page would misstate the basis.
}


class ScopeError(Exception):
    """Raised when a URL has no allowed access basis (step 1 default deny)."""


def _coerce_basis(pattern: str, value: "AccessBasis | str") -> AccessBasis:
    """Validate a registry value against the access_basis controlled list."""
    try:
        return AccessBasis(value)
    except ValueError as exc:
        raise ScopeError(
            f"Registry entry {pattern!r} has invalid access basis {value!r}; "
            f"allowed values: {[b.value for b in AccessBasis]}"
        ) from exc


def classify_url(url: str, registry: Registry | None = None) -> AccessBasis:
    """Classify a source URL to an access basis, or raise ScopeError.

    Collection Standard step 1 (Scope gate): before navigation, classify
    the source URL as official_api, account_export,
    public_page_permitted, archive, or local_owned. Unregistered URLs
    are denied by default. The most specific matching pattern wins:
    URL-prefix and exact-host patterns beat suffix patterns, and longer
    patterns beat shorter ones.
    """
    if not isinstance(url, str) or not url.strip():
        raise ScopeError("Scope gate: empty URL cannot be classified; capture may not start.")
    raw = url.strip()
    registry = DEFAULT_SCOPE_REGISTRY if registry is None else registry
    parts = urlsplit(raw)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")

    # (priority, pattern_length, pattern, value); higher tuple wins.
    best: tuple[int, int, str, "AccessBasis | str"] | None = None

    normalized = raw.lower()
    for pattern, value in registry.items():
        p = pattern.strip().lower()
        if not p:
            continue
        candidate: tuple[int, int, str, "AccessBasis | str"] | None = None
        if "://" in p:
            # URL-prefix pattern; the only way to allow non-web schemes.
            if normalized == p or normalized.startswith(p.rstrip("/") + "/"):
                candidate = (2, len(p), pattern, value)
        elif host:
            if p.startswith("*."):
                suffix = p[1:]  # ".example.com"
                if host.endswith(suffix) and host != suffix.lstrip("."):
                    candidate = (1, len(p), pattern, value)
            elif host == p:
                candidate = (2, len(p), pattern, value)
            elif host.endswith("." + p):
                candidate = (1, len(p), pattern, value)
        if candidate is not None and (best is None or candidate[:2] > best[:2]):
            best = candidate

    if best is None:
        shown = host or scheme or raw
        raise ScopeError(
            f"Scope gate: no allowed access basis registered for {shown!r} "
            f"(url {raw!r}); capture may not start (default deny)."
        )
    _, _, pattern, value = best
    return _coerce_basis(pattern, value)
