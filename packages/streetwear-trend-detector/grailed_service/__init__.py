"""Grailed Market Data Service.

A strict, incremental extension of the existing `resale/` layer that captures
immutable, append-only listing *snapshots* (repeated observations of a listing
over time) into a separate Parquet lake, and derives DuckDB-in-place analytics
views from that immutable history.

The canonical cross-source contract is reused verbatim from `resale/schema.py`;
this package only adds the snapshot-observation extension on top of it.
"""
