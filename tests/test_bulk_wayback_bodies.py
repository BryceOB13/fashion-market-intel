"""Tests for archived snapshot body decoding and bulk listing harvest.

Everything is offline. The centerpiece is the gzip trap: the archive's
raw-replay mode returns the origin's stored response, which Grailed served
gzip-encoded, and a client that neither negotiates nor detects that
encoding gets binary noise. The dangerous part is that the failure is
silent, so these tests pin both halves: that a compressed body is decoded,
and that a body which cannot yield real fields is REJECTED rather than
stored as a row whose only populated value came from the URL.
"""

from __future__ import annotations

import gzip
import json

import pytest

from fmi.capture.bulk.wayback_bulk import (
    decode_snapshot_body,
    harvest_archived_listings,
    is_hollow_intake_row,
)

LISTING_URL = "https://www.grailed.com/listings/100001119-saint-laurent-crash-jeans"

# Shaped like the real payload verified live 2026-07-24.
LISTING_PAYLOAD = {
    "props": {
        "pageProps": {
            "listing": {
                "id": 100001119,
                "title": "FW16 Saint Laurent Hedi Slimane Crash Distressed Denim Jeans",
                "designerNames": "Saint Laurent Paris",
                "price": 325,
                "sold": False,
                "soldAt": None,
                "soldPrice": 0,
                "createdAt": "2026-07-03T16:56:57.318Z",
                "prettySize": "US 27",
                "condition": "is_gently_used",
                "department": "menswear",
                "category": "bottoms",
                "subcategory": "Jeans",
                "seller": {"id": 7, "username": "rokuz", "location": "United States"},
                "hidden": False,
                "deleted": False,
            }
        }
    }
}

FULL_HTML = (
    '<html><body><script id="__NEXT_DATA__">'
    + json.dumps(LISTING_PAYLOAD)
    + "</script></body></html>"
)

# What the archive stored for a capture that never got the hydration
# payload: a shell with no __NEXT_DATA__ and no JSON-LD.
SHELL_HTML = "<html><body><div>Please enable JavaScript</div></body></html>"


# --- the gzip trap ---------------------------------------------------------


def test_gzip_body_is_decoded_even_when_the_header_omits_it():
    compressed = gzip.compress(FULL_HTML.encode("utf-8"))
    # The archive did not declare the encoding.
    text, sniffed = decode_snapshot_body(compressed, content_encoding=None)
    assert "__NEXT_DATA__" in text
    assert text == FULL_HTML
    assert sniffed is True


def test_gzip_body_is_decoded_and_not_flagged_when_declared():
    compressed = gzip.compress(FULL_HTML.encode("utf-8"))
    text, sniffed = decode_snapshot_body(compressed, content_encoding="gzip")
    assert text == FULL_HTML
    # Declared, so nothing had to be sniffed.
    assert sniffed is False


def test_plain_body_passes_through_untouched():
    text, sniffed = decode_snapshot_body(FULL_HTML.encode("utf-8"), None)
    assert text == FULL_HTML
    assert sniffed is False


def test_undecoded_gzip_would_produce_a_hollow_row_which_is_rejected():
    """The trap, stated as a test: skip the decode and the data is garbage.

    This is why decode_snapshot_body exists. Parsing the raw compressed
    bytes yields no usable fields, and is_hollow_intake_row is the guard
    that stops such a row from ever being stored.
    """
    from datetime import datetime, timezone

    from fmi.capture.adapters import get_adapter

    compressed = gzip.compress(FULL_HTML.encode("utf-8"))
    undecoded = compressed.decode("utf-8", errors="replace")
    parsed = get_adapter("Grailed").parse(
        undecoded, LISTING_URL, datetime(2026, 7, 11, tzinfo=timezone.utc)
    )
    assert is_hollow_intake_row(parsed.intake_row) is True

    # Decoded first, the very same bytes parse into real content.
    text, _ = decode_snapshot_body(compressed, None)
    good = get_adapter("Grailed").parse(
        text, LISTING_URL, datetime(2026, 7, 11, tzinfo=timezone.utc)
    )
    assert is_hollow_intake_row(good.intake_row) is False
    assert good.intake_row["brand"] == "Saint Laurent Paris"
    assert good.intake_row["asking_price"] == "325"


def test_decode_rejects_a_non_bytes_body():
    with pytest.raises(TypeError):
        decode_snapshot_body(12345)  # type: ignore[arg-type]


def test_broken_gzip_does_not_raise_and_stays_hollow():
    # Truncated gzip: decoding fails, and the result must not pretend to
    # be content.
    broken = gzip.compress(FULL_HTML.encode("utf-8"))[:40]
    text, sniffed = decode_snapshot_body(broken, None)
    assert isinstance(text, str)
    assert "__NEXT_DATA__" not in text
    assert sniffed is False


# --- hollow row guard -----------------------------------------------------


def test_hollow_row_detection():
    assert is_hollow_intake_row({"listing_id": "123"}) is True
    assert is_hollow_intake_row({"listing_id": "123", "brand": "Palace"}) is False
    assert is_hollow_intake_row({"listing_id": "123", "item_name": "Tee"}) is False


# --- bulk harvest ---------------------------------------------------------


class _Snap:
    """Minimal stand-in for a CDX Snapshot."""

    def __init__(self, url, stamp, body, encoding=None):
        from datetime import datetime, timezone

        self.original_url = url
        self.raw_replay_url = f"https://web.archive.org/web/{stamp}id_/{url}"
        self._observed = datetime(2026, 7, 11, 22, 59, 30, tzinfo=timezone.utc)
        self.body = body
        self.encoding = encoding

    @property
    def observation_time(self):
        return self._observed


class _Series(list):
    pass


class _Client:
    def __init__(self, snaps):
        self._snaps = snaps
        self.limiter = None
        self.requested_limits = []

    def snapshots(self, url, **kwargs):
        self.requested_limits.append(kwargs.get("limit"))
        return _Series(self._snaps)


def _fetch_from(snaps):
    lookup = {s.raw_replay_url: s for s in snaps}

    def fetch(target):
        snap = lookup[target]
        return (snap.body, snap.encoding)

    return fetch


def test_harvest_parses_gzip_archived_captures_into_real_rows():
    compressed = gzip.compress(FULL_HTML.encode("utf-8"))
    snaps = [_Snap(LISTING_URL, "20260711225930", compressed, None)]
    client = _Client(snaps)

    rows, report = harvest_archived_listings(
        "grailed.com/listings*",
        "Grailed",
        client=client,
        max_snapshots=5,
        fetch_bytes=_fetch_from(snaps),
    )

    assert report["rows_parsed"] == 1
    assert len(rows) == 1
    assert report["gzip_sniffed"] == 1
    assert report["hollow_rows_rejected"] == 0
    row = rows[0]
    assert row["brand"] == "Saint Laurent Paris"
    assert row["asking_price"] == "325"
    # observed_at is the ARCHIVE capture time, and provenance points at
    # the archive rather than the origin.
    assert row["observed_at"].startswith("2026-07-11")
    assert row["capture_method"] == "official_api"
    assert row["requested_url"] == LISTING_URL
    assert "web.archive.org" in row["final_url"]


def test_harvest_rejects_a_capture_with_no_payload_instead_of_storing_it():
    snaps = [_Snap(LISTING_URL, "20260711225930", SHELL_HTML.encode("utf-8"), None)]
    client = _Client(snaps)
    rows, report = harvest_archived_listings(
        "grailed.com/listings*",
        "Grailed",
        client=client,
        max_snapshots=5,
        fetch_bytes=_fetch_from(snaps),
    )
    assert rows == []
    assert report["rows_parsed"] == 0
    assert report["hollow_rows_rejected"] == 1
    assert any("stored no hydration payload" in n for n in report["notes"])


def test_harvest_always_requests_a_bounded_cdx_limit():
    """An unbounded wildcard CDX query returns nothing, so a limit is required."""
    snaps = [_Snap(LISTING_URL, "20260711225930", FULL_HTML.encode("utf-8"), None)]
    client = _Client(snaps)
    harvest_archived_listings(
        "grailed.com/listings*",
        "Grailed",
        client=client,
        max_snapshots=5,
        fetch_bytes=_fetch_from(snaps),
    )
    assert client.requested_limits
    limit = client.requested_limits[0]
    assert isinstance(limit, int) and limit >= 5


def test_harvest_reports_truncation_rather_than_implying_full_coverage():
    bodies = [
        _Snap(f"{LISTING_URL}-{i}", f"2026071122593{i}", FULL_HTML.encode("utf-8"))
        for i in range(4)
    ]
    client = _Client(bodies)
    rows, report = harvest_archived_listings(
        "grailed.com/listings*",
        "Grailed",
        client=client,
        max_snapshots=2,
        fetch_bytes=_fetch_from(bodies),
    )
    assert len(rows) == 2
    assert report["stopped_reason"] == "max_snapshots"
    assert any("bounded sample" in n for n in report["notes"])


def test_harvest_survives_a_single_fetch_failure():
    good = _Snap(f"{LISTING_URL}-ok", "20260711225930", FULL_HTML.encode("utf-8"))
    bad = _Snap(f"{LISTING_URL}-bad", "20260711225931", b"")

    def fetch(target):
        if target == bad.raw_replay_url:
            raise OSError("archive timed out")
        return (good.body, None)

    client = _Client([bad, good])
    rows, report = harvest_archived_listings(
        "grailed.com/listings*",
        "Grailed",
        client=client,
        max_snapshots=5,
        fetch_bytes=fetch,
    )
    assert report["fetch_failures"] == 1
    assert report["rows_parsed"] == 1
    assert len(rows) == 1


def test_harvest_skips_already_harvested_urls_before_spending_a_fetch():
    # The archive fetch is the expensive step, so resuming must drop finished
    # URLs before downloading them -- not download and filter afterwards.
    compressed = gzip.compress(FULL_HTML.encode("utf-8"))
    snaps = [_Snap(LISTING_URL, "20260711225930", compressed, None)]
    client = _Client(snaps)
    fetched: list[str] = []

    def counting_fetch(target):
        fetched.append(target)
        return _fetch_from(snaps)(target)

    rows, report = harvest_archived_listings(
        "grailed.com/listings*",
        "Grailed",
        client=client,
        max_snapshots=5,
        fetch_bytes=counting_fetch,
        skip_urls={LISTING_URL},
    )

    assert rows == []
    assert fetched == []  # the whole point: no request was spent
    assert report["skipped_already_harvested"] == 1
    assert report["bodies_fetched"] == 0


def test_harvest_widens_the_cdx_page_to_cover_already_harvested_urls():
    # Without headroom a resumed run would spend its entire CDX page
    # re-reading finished work and collect nothing new.
    snaps = [_Snap(LISTING_URL, "20260711225930", b"", None)]
    client = _Client(snaps)
    harvest_archived_listings(
        "grailed.com/listings*",
        "Grailed",
        client=client,
        max_snapshots=10,
        fetch_bytes=_fetch_from(snaps),
        skip_urls={f"https://www.grailed.com/listings/{n}" for n in range(50)},
    )
    assert client.requested_limits[0] == 40 + 50
