"""Per-source page adapters (Source Mappings and Source Overview sheets).

Each adapter turns one captured page into a flat Data Intake row keyed by
the intake column contract, preserving exact source language and honoring
the never-rules enforced in SourceAdapter.finalize (page adapters never
emit sold_at; a sold_price requires an explicit sold status). ADAPTERS
maps each adapter's SOURCE name to its class so the capture layer can
select an adapter by source.
"""

from fmi.capture.adapters.base import (
    AdapterContractError,
    ParsedObservation,
    SourceAdapter,
)
from fmi.capture.adapters.brand_pages import BrandPageAdapter
from fmi.capture.adapters.depop import DepopAdapter
from fmi.capture.adapters.goat import GoatAdapter
from fmi.capture.adapters.grailed import GrailedAdapter
from fmi.capture.adapters.mercari import MercariAdapter
from fmi.capture.adapters.poshmark import PoshmarkAdapter
from fmi.capture.adapters.therealreal import TheRealRealAdapter
from fmi.capture.adapters.vestiaire import VestiaireAdapter
from fmi.capture.adapters.vinted import VintedAdapter
from fmi.capture.adapters.vogue_runway import VogueRunwayAdapter
from fmi.capture.adapters.wayback import WaybackAdapter

ADAPTER_CLASSES: tuple[type[SourceAdapter], ...] = (
    GrailedAdapter,
    VestiaireAdapter,
    PoshmarkAdapter,
    DepopAdapter,
    GoatAdapter,
    TheRealRealAdapter,
    VogueRunwayAdapter,
    BrandPageAdapter,
    WaybackAdapter,
    VintedAdapter,
    MercariAdapter,
)

ADAPTERS: dict[str, type[SourceAdapter]] = {
    cls.SOURCE: cls for cls in ADAPTER_CLASSES
}


def get_adapter(source: str) -> SourceAdapter:
    """Instantiate the adapter registered for a source, or raise KeyError."""
    return ADAPTERS[source]()


__all__ = [
    "ADAPTERS",
    "ADAPTER_CLASSES",
    "AdapterContractError",
    "ParsedObservation",
    "SourceAdapter",
    "get_adapter",
    "BrandPageAdapter",
    "DepopAdapter",
    "GoatAdapter",
    "GrailedAdapter",
    "MercariAdapter",
    "PoshmarkAdapter",
    "TheRealRealAdapter",
    "VestiaireAdapter",
    "VintedAdapter",
    "VogueRunwayAdapter",
    "WaybackAdapter",
]
