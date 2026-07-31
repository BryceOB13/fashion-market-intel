"""Content-hash contract for the archive harvest path.

A per-observation UUID must never stand in for a content hash. It is unique
by construction, so an unchanged listing recaptured later would read as new
content and write a duplicate snapshot -- silently defeating the dedup the
archive baseline depends on.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "grailed_archive_harvest.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("grailed_archive_harvest", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


harvest = _load_module()


def test_existing_content_hash_is_preserved():
    row = {"content_sha256": "abc123", "listing_id": "1", "item_name": "tee"}
    assert harvest.content_hash_for(row) == "abc123"


def test_hash_is_stable_for_identical_content():
    a = {"listing_id": "1", "brand": "Rick Owens", "asking_price": "325"}
    b = {"listing_id": "1", "brand": "Rick Owens", "asking_price": "325"}
    assert harvest.content_hash_for(a) == harvest.content_hash_for(b)


def test_hash_changes_when_a_substantive_field_changes():
    base = {"listing_id": "1", "brand": "Rick Owens", "asking_price": "325"}
    dropped = {"listing_id": "1", "brand": "Rick Owens", "asking_price": "295"}
    assert harvest.content_hash_for(base) != harvest.content_hash_for(dropped)


def test_hash_ignores_non_substantive_fields():
    # requested_url/final_url carry the archive timestamp, which changes on
    # every recapture; including them would make every snapshot look new.
    a = {"listing_id": "1", "brand": "Rick Owens", "final_url": "…/20260711/x"}
    b = {"listing_id": "1", "brand": "Rick Owens", "final_url": "…/20260815/x"}
    assert harvest.content_hash_for(a) == harvest.content_hash_for(b)


def test_empty_row_yields_none_rather_than_a_unique_id():
    assert harvest.content_hash_for({"listing_id": None}) is None
    assert harvest.content_hash_for({}) is None


def test_hash_is_never_a_fresh_uuid_for_repeated_captures():
    row = {"listing_id": "42", "brand": "Undercover", "item_name": "jacket"}
    assert harvest.content_hash_for(row) == harvest.content_hash_for(dict(row))
    assert len(harvest.content_hash_for(row)) == 64  # sha256 hex
