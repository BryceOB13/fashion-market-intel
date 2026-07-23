"""Entity and collection linking.

Implements the entity_links contract of the Unified Schema sheet and the
"Collection attribution" row of the Metrics sheet: every link carries a
method from the controlled link_method domain, a 0 to 1 confidence, and
evidence lineage for any non-exact method. Attribution keeps multiple
candidates rather than silently picking one, pending human review.
"""

from fmi.linking.collection_attribution import (
    ATTRIBUTION_VERSION,
    AttributionSignals,
    CollectionAttributor,
)
from fmi.linking.entity_resolution import (
    EntityResolver,
    ResolutionCandidate,
    build_link_row,
)

__all__ = [
    "ATTRIBUTION_VERSION",
    "AttributionSignals",
    "CollectionAttributor",
    "EntityResolver",
    "ResolutionCandidate",
    "build_link_row",
]
