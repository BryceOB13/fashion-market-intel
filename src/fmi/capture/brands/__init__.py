"""Brand registries: the named, in-bounds first-party sources we read from.

A registry here is *data*, not code that fetches. It records which brand
sits on which host, what that host actually answered when we last probed
it, and the facts a parser cannot infer from the payload alone (currency
being the one that matters most -- see live_retail). Keeping the probe
result beside the host is the whole point: a registry that lists only the
brands that worked reads like a curated success story, and the next
engineer re-probes the six dead hosts by hand to find out why they are
missing.
"""

from fmi.capture.brands.live_retail import (
    LIVE_RETAIL_BRANDS,
    LiveRetailBrand,
    ProbeStatus,
    brand_for_host,
    live_brands,
)

__all__ = [
    "LIVE_RETAIL_BRANDS",
    "LiveRetailBrand",
    "ProbeStatus",
    "brand_for_host",
    "live_brands",
]
