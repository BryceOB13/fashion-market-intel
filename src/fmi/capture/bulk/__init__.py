"""Bulk harvest modules: many rows from one request.

Each module in this package follows the hub-grid pattern established by
fmi.capture.adapters.grailed_grid: one fetched document yields many rows
plus, where the source exposes one, a cohort-level census. Nothing here
relaxes the Collection Standard. Every module paces itself through
fmi.capture.rate_limit.DomainRateLimiter, and treats a 403 or a challenge
page as a stop condition for that route.

Submodules are imported lazily by callers so that one module's optional
dependencies never become an import cost for the others.
"""

from __future__ import annotations

__all__: list[str] = []
