"""DuckDB schema layer for the Fashion Market Intelligence System.

Implements the Unified Schema and Table Model sheets: runtime DDL
generation for the 16 canonical tables, read-only analytical views and
connection management. Submodules:

- fmi.db.ddl: build_ddl() and table_ddl() generated from the spec.
- fmi.db.views: read view definitions and ALLOWLISTED_VIEWS.
- fmi.db.connection: connect() with optional idempotent schema apply.
"""

from __future__ import annotations

__all__ = ["connection", "ddl", "views"]
