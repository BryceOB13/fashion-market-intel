"""Tests for the human-in-the-loop capture bridge (Collection Standard sheet).

The bridge exists because some sources are not fetched automatically,
so the human's own browser produces
the HTML. These tests pin the compliance behavior that makes that
acceptable: a challenge page is never parsed as content, the same page
handed over twice does not become two snapshots, the observation time
stays the browser's time and not the parser's, the step 4 identity
record (profile name and authentication flag) reaches capture_runs, and
an unknown host or a page with no URL is refused instead of guessed at.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

from fmi.capture import hitl
from fmi.capture.hitl import (
    HitlPage,
    infer_source,
    ingest_directory,
    ingest_html_file,
    ingest_page,
    next_targets,
)
from fmi.db.connection import connect

OBS = datetime(2026, 7, 24, 15, 30, 0, tzinfo=timezone.utc)

LISTING_URL = "https://www.grailed.com/listings/94381164-palace-palace-posh-knit-navy"

# Shape verified live 2026-07-23 against Grailed's own __NEXT_DATA__
# hydration payload (see fmi.capture.adapters.grailed).
GRAILED_LISTING = {
    "id": 94381164,
    "title": "Palace Posh Knit Navy",
    "createdAt": "2026-06-27T02:01:01.541Z",
    "priceUpdatedAt": "2026-07-01T13:46:19.223Z",
    "sold": False,
    "soldAt": None,
    "soldPrice": 0,
    "price": 899,
    "size": "L",
    "prettySize": "US L",
    "condition": "is_gently_used",
    "department": "menswear",
    "category": "tops",
    "subcategory": "Sweaters & Knitwear",
    "designerNames": "Palace",
    "seller": {"id": 42, "username": "knitseller", "location": "United States"},
    "repostId": None,
    "hidden": False,
    "deleted": False,
}

CHALLENGE_HTML = (
    "<html><head><title>Attention Required! | Cloudflare</title></head>"
    "<body><h1>Sorry, you have been blocked</h1>"
    "<p>You are unable to access grailed.com</p></body></html>"
)


def grailed_html(listing: dict | None = None, canonical: str | None = None) -> str:
    """A page shaped like the real Grailed Next.js payload structure."""
    payload = json.dumps({"props": {"pageProps": {"listing": listing or GRAILED_LISTING}}})
    link = f'<link rel="canonical" href="{canonical}"/>' if canonical else ""
    return (
        "<html><head><title>Palace Posh Knit Navy - Grailed</title>"
        f"{link}</head><body><h1>Palace Posh Knit Navy</h1>"
        f'<script id="__NEXT_DATA__">{payload}</script></body></html>'
    )


@pytest.fixture()
def conn():
    connection = connect(":memory:", apply_schema=True)
    yield connection
    connection.close()


def counts(conn) -> dict[str, int]:
    return {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("capture_runs", "raw_observations", "resale_listings", "listing_snapshots")
    }


def runs(conn) -> list[tuple]:
    return conn.execute(
        "SELECT capture_method, result_status, source, query_manifest_json "
        "FROM capture_runs ORDER BY started_at"
    ).fetchall()


# --- success path -----------------------------------------------------------


def test_success_writes_one_observation_one_snapshot_and_a_manual_entry_run(conn, tmp_path):
    page = HitlPage(
        url=LISTING_URL,
        html=grailed_html(),
        observed_at=OBS,
        http_status=200,
        profile_name="operator-profile-v1",
        authenticated=True,
    )
    result = ingest_page(conn, page, artifacts_root=tmp_path)

    assert result.outcome == "success", result.message
    assert result.listing_id == "94381164"
    assert result.source == "Grailed"
    assert counts(conn) == {
        "capture_runs": 1,
        "raw_observations": 1,
        "resale_listings": 1,
        "listing_snapshots": 1,
    }

    capture_method, result_status, source, _manifest = runs(conn)[0]
    assert (capture_method, result_status, source) == ("manual_entry", "success", "Grailed")

    snapshot = conn.execute(
        "SELECT source, listing_id, observed_at, status, asking_price, currency, "
        "sold_price, sold_at FROM listing_snapshots"
    ).fetchone()
    assert snapshot[0] == "Grailed"
    assert snapshot[1] == "94381164"
    assert snapshot[2] == OBS
    assert snapshot[3] == "active"
    assert float(snapshot[4]) == 899.0
    assert snapshot[5] == "USD"
    # An ask is never a sale: an active page leaves both sale facts null.
    assert snapshot[6] is None and snapshot[7] is None

    listing = conn.execute(
        "SELECT brand, item_name, size_label, seller_id, canonical_url FROM resale_listings"
    ).fetchone()
    assert listing[0] == "Palace"
    assert listing[1] == "Palace Posh Knit Navy"
    assert listing[3] == "knitseller"
    assert listing[4] == LISTING_URL


def test_success_writes_hashed_artifact_bundle_and_links_it(conn, tmp_path):
    result = ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=grailed_html(), observed_at=OBS),
        artifacts_root=tmp_path,
    )
    assert result.outcome == "success"

    row = conn.execute(
        "SELECT content_sha256, raw_html_path, visible_text_path, canonical_url, "
        "http_status, source_record_type, capture_id FROM raw_observations"
    ).fetchone()
    assert row[0] == result.content_sha256
    assert (tmp_path / "Grailed" / "2026-07-24" / result.observation_id / "raw.html").is_file()
    assert row[1].endswith("raw.html")
    assert row[2].endswith("visible.txt")
    assert row[5] == "listing"
    # The observation points at the run that produced it.
    assert str(row[6]) == result.capture_id


def test_dedupe_key_is_the_sha256_of_the_handed_over_html(conn, tmp_path):
    import hashlib

    html = grailed_html()
    expected = hashlib.sha256(html.encode("utf-8")).hexdigest()
    result = ingest_page(
        conn, HitlPage(url=LISTING_URL, html=html, observed_at=OBS), artifacts_root=tmp_path
    )
    assert result.content_sha256 == expected
    assert conn.execute("SELECT content_sha256 FROM raw_observations").fetchone()[0] == expected
    assert json.loads(runs(conn)[0][3])["content_sha256"] == expected


def test_profile_name_and_authentication_land_in_the_persisted_manifest(conn, tmp_path):
    ingest_page(
        conn,
        HitlPage(
            url=LISTING_URL,
            html=grailed_html(),
            observed_at=OBS,
            profile_name="operator-profile-v1",
            authenticated=True,
            notes="opened from my own signed-in session",
        ),
        artifacts_root=tmp_path,
    )
    manifest = json.loads(runs(conn)[0][3])
    # Collection Standard step 4: record profile name and whether
    # authentication was used.
    assert manifest["profile_name"] == "operator-profile-v1"
    assert manifest["authenticated"] is True
    assert manifest["notes"] == "opened from my own signed-in session"
    assert manifest["mode"] == "human_in_the_loop"
    assert manifest["evasion"] == "standard_fixed_context"
    assert manifest["surface"] == "human_browser"
    assert manifest["requested_url"] == LISTING_URL


def test_authenticated_defaults_to_false_and_is_still_recorded(conn, tmp_path):
    ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=grailed_html(), observed_at=OBS),
        artifacts_root=tmp_path,
    )
    manifest = json.loads(runs(conn)[0][3])
    assert manifest["authenticated"] is False
    assert manifest["profile_name"] is None


# --- challenge and error pages ---------------------------------------------


def test_cloudflare_challenge_is_never_content(conn, tmp_path):
    result = ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=CHALLENGE_HTML, observed_at=OBS),
        artifacts_root=tmp_path,
    )
    assert result.outcome == "challenge"
    assert result.observation_id is None
    assert result.listing_id is None
    assert counts(conn) == {
        "capture_runs": 1,
        "raw_observations": 0,
        "resale_listings": 0,
        "listing_snapshots": 0,
    }
    capture_method, result_status, _source, manifest = runs(conn)[0]
    assert (capture_method, result_status) == ("manual_entry", "blocked")
    assert json.loads(manifest)["page_class"] == "challenge"


def test_http_403_handover_is_blocked_even_with_content_looking_html(conn, tmp_path):
    result = ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=grailed_html(), observed_at=OBS, http_status=403),
        artifacts_root=tmp_path,
    )
    assert result.outcome == "challenge"
    assert counts(conn)["listing_snapshots"] == 0
    assert runs(conn)[0][1] == "blocked"


def test_http_500_handover_is_a_validation_failed_run_not_content(conn, tmp_path):
    result = ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=grailed_html(), observed_at=OBS, http_status=500),
        artifacts_root=tmp_path,
    )
    assert result.outcome == "error"
    assert counts(conn)["raw_observations"] == 0
    assert runs(conn)[0][1] == "validation_failed"


def test_missing_http_status_is_not_treated_as_failure(conn, tmp_path):
    # A human handover often carries no status code. That absence is not
    # evidence of a block; the markers in the HTML still decide.
    result = ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=grailed_html(), observed_at=OBS),
        artifacts_root=tmp_path,
    )
    assert result.outcome == "success"


# --- dedupe ----------------------------------------------------------------


def test_reingesting_identical_html_is_unchanged_and_adds_no_snapshot(conn, tmp_path):
    html = grailed_html()
    first = ingest_page(
        conn, HitlPage(url=LISTING_URL, html=html, observed_at=OBS), artifacts_root=tmp_path
    )
    assert first.outcome == "success"

    second = ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=html, observed_at=OBS + timedelta(hours=2)),
        artifacts_root=tmp_path,
    )
    assert second.outcome == "unchanged"
    assert second.observation_id == first.observation_id
    assert second.content_sha256 == first.content_sha256

    after = counts(conn)
    assert after["raw_observations"] == 1
    assert after["listing_snapshots"] == 1
    assert after["resale_listings"] == 1
    # The re-handover is still audited, as a skipped run.
    assert after["capture_runs"] == 2
    assert [row[1] for row in runs(conn)] == ["success", "skipped"]
    assert json.loads(runs(conn)[1][3])["duplicate_of"] == first.observation_id


def test_changed_html_for_the_same_listing_adds_a_second_snapshot(conn, tmp_path):
    ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=grailed_html(), observed_at=OBS),
        artifacts_root=tmp_path,
    )
    repriced = dict(GRAILED_LISTING, price=799)
    later = ingest_page(
        conn,
        HitlPage(
            url=LISTING_URL,
            html=grailed_html(repriced),
            observed_at=OBS + timedelta(days=1),
        ),
        artifacts_root=tmp_path,
    )
    assert later.outcome == "success"
    after = counts(conn)
    assert after["raw_observations"] == 2
    assert after["listing_snapshots"] == 2
    # resale_listings is the identity row: still one per listing.
    assert after["resale_listings"] == 1
    prices = [
        float(value)
        for (value,) in conn.execute(
            "SELECT asking_price FROM listing_snapshots ORDER BY observed_at"
        ).fetchall()
    ]
    assert prices == [899.0, 799.0]


# --- observation time (step 10) -------------------------------------------


def test_explicit_observed_at_is_preserved_verbatim(conn, tmp_path):
    handed_over = datetime(2026, 7, 20, 8, 5, 30, tzinfo=timezone.utc)
    page = HitlPage(url=LISTING_URL, html=grailed_html(), observed_at=handed_over)
    assert page.observed_at == handed_over
    assert page.observed_at_basis == "explicit"

    result = ingest_page(conn, page, artifacts_root=tmp_path)
    assert result.outcome == "success"
    stored = conn.execute("SELECT observed_at FROM raw_observations").fetchone()[0]
    assert stored == handed_over
    assert conn.execute("SELECT observed_at FROM listing_snapshots").fetchone()[0] == handed_over
    manifest = json.loads(runs(conn)[0][3])
    assert manifest["observed_at"] == handed_over.isoformat()
    assert manifest["observed_at_basis"] == "explicit"
    # The artifact bundle is filed under the observation date, not today.
    assert (tmp_path / "Grailed" / "2026-07-20" / result.observation_id).is_dir()


def test_observed_at_defaults_to_now_when_the_handover_is_live():
    before = datetime.now(timezone.utc)
    page = HitlPage(url=LISTING_URL, html=grailed_html())
    after = datetime.now(timezone.utc)
    assert before <= page.observed_at <= after
    assert page.observed_at_basis == "ingest_time"


def test_naive_observed_at_is_read_as_utc():
    page = HitlPage(
        url=LISTING_URL, html=grailed_html(), observed_at=datetime(2026, 7, 20, 8, 5, 30)
    )
    assert page.observed_at == datetime(2026, 7, 20, 8, 5, 30, tzinfo=timezone.utc)


# --- refusals: no URL, unknown host --------------------------------------


def test_page_without_a_url_is_an_error_and_writes_nothing(conn, tmp_path):
    result = ingest_page(
        conn, HitlPage(url="", html=grailed_html(), observed_at=OBS), artifacts_root=tmp_path
    )
    assert result.outcome == "error"
    assert "URL" in result.message
    assert counts(conn) == {
        "capture_runs": 0,
        "raw_observations": 0,
        "resale_listings": 0,
        "listing_snapshots": 0,
    }


def test_empty_html_handover_is_an_error_and_writes_nothing(conn, tmp_path):
    result = ingest_page(
        conn, HitlPage(url=LISTING_URL, html="   ", observed_at=OBS), artifacts_root=tmp_path
    )
    assert result.outcome == "error"
    assert counts(conn)["capture_runs"] == 0


def test_unchanged_non_listing_page_reports_no_listing_id(conn, tmp_path):
    first = ingest_page(
        conn, HitlPage(url=VOGUE_URL, html=VOGUE_HTML, observed_at=OBS), artifacts_root=tmp_path
    )
    again = ingest_page(
        conn, HitlPage(url=VOGUE_URL, html=VOGUE_HTML, observed_at=OBS), artifacts_root=tmp_path
    )
    assert again.outcome == "unchanged"
    assert again.observation_id == first.observation_id
    assert again.listing_id is None


def test_unknown_host_is_refused_rather_than_parsed_with_a_guessed_adapter(conn, tmp_path):
    result = ingest_page(
        conn,
        HitlPage(
            url="https://www.example-marketplace.com/item/1",
            html=grailed_html(),
            observed_at=OBS,
        ),
        artifacts_root=tmp_path,
    )
    assert result.outcome == "error"
    assert result.observation_id is None
    assert counts(conn)["capture_runs"] == 0
    assert counts(conn)["listing_snapshots"] == 0


def test_source_inference_per_host():
    assert infer_source("https://www.grailed.com/listings/1-x") == "Grailed"
    assert infer_source("https://grailed.com/listings/1-x") == "Grailed"
    assert infer_source("https://www.goat.com/sneakers/air-jordan-1") == "GOAT"
    assert infer_source("https://us.vestiairecollective.com/x/y-123.shtml") == "Vestiaire"
    assert infer_source("https://poshmark.com/listing/abc-123") == "Poshmark"
    assert infer_source("https://www.depop.com/products/seller-thing/") == "Depop"
    assert infer_source("https://www.therealreal.com/products/women/x") == "The RealReal"
    assert infer_source("https://www.vogue.com/fashion-shows/spring-2026/x") == "Vogue Runway"
    assert infer_source("https://www.stockx.com/air-jordan-1") is None
    assert infer_source("https://notgrailed.com/listings/1-x") is None
    assert infer_source("") is None
    assert infer_source(None) is None


def test_explicit_source_overrides_inference(conn, tmp_path):
    # A mirror or regional host the map does not know, handed over with
    # the source stated by the human, still needs a registered scope
    # entry: step 1 is default deny and the bridge does not skip it.
    result = ingest_page(
        conn,
        HitlPage(url="https://grailed-mirror.test/listings/1-x", html=grailed_html()),
        source="Grailed",
        artifacts_root=tmp_path,
    )
    assert result.outcome == "error"
    assert "Scope gate" in result.message


# --- file and directory handover ------------------------------------------


def test_ingest_html_file_uses_the_canonical_link_when_no_url_is_given(conn, tmp_path):
    saved = tmp_path / "pages"
    saved.mkdir()
    path = saved / "listing.html"
    path.write_text(grailed_html(canonical=LISTING_URL), encoding="utf-8")

    result = ingest_html_file(conn, path, artifacts_root=tmp_path / "artifacts")
    assert result.outcome == "success", result.message
    assert result.url == LISTING_URL
    canonical = conn.execute("SELECT canonical_url FROM raw_observations").fetchone()[0]
    assert canonical == LISTING_URL
    assert json.loads(runs(conn)[0][3])["surface"] == "saved_html_file"


def test_ingest_html_file_reads_a_sidecar_url_file(conn, tmp_path):
    path = tmp_path / "listing.html"
    path.write_text(grailed_html(), encoding="utf-8")
    (tmp_path / "listing.url").write_text(f"URL={LISTING_URL}\n", encoding="utf-8")

    result = ingest_html_file(conn, path, artifacts_root=tmp_path / "artifacts")
    assert result.outcome == "success"
    assert result.url == LISTING_URL


def test_ingest_html_file_reads_a_sidecar_json_handover(conn, tmp_path):
    path = tmp_path / "listing.html"
    path.write_text(grailed_html(), encoding="utf-8")
    (tmp_path / "listing.html.json").write_text(
        json.dumps(
            {
                "url": LISTING_URL,
                "observed_at": "2026-07-21T11:00:00+00:00",
                "http_status": 200,
                "profile_name": "extension-profile-v2",
                "authenticated": False,
                "notes": "handed over by the browser extension",
            }
        ),
        encoding="utf-8",
    )

    result = ingest_html_file(conn, path, artifacts_root=tmp_path / "artifacts")
    assert result.outcome == "success"
    stored = conn.execute("SELECT observed_at, http_status FROM raw_observations").fetchone()
    assert stored[0] == datetime(2026, 7, 21, 11, 0, tzinfo=timezone.utc)
    assert stored[1] == 200
    manifest = json.loads(runs(conn)[0][3])
    assert manifest["profile_name"] == "extension-profile-v2"
    assert manifest["notes"] == "handed over by the browser extension"


def test_saved_file_without_any_url_is_an_error_not_a_guess(conn, tmp_path):
    path = tmp_path / "listing.html"
    path.write_text(grailed_html(), encoding="utf-8")

    result = ingest_html_file(conn, path, artifacts_root=tmp_path / "artifacts")
    assert result.outcome == "error"
    assert "URL" in result.message
    assert counts(conn)["capture_runs"] == 0


def test_saved_file_observed_at_defaults_to_the_file_mtime(conn, tmp_path):
    import os

    path = tmp_path / "listing.html"
    path.write_text(grailed_html(canonical=LISTING_URL), encoding="utf-8")
    saved_at = datetime(2026, 7, 22, 9, 15, 0, tzinfo=timezone.utc)
    os.utime(path, (saved_at.timestamp(), saved_at.timestamp()))

    result = ingest_html_file(conn, path, artifacts_root=tmp_path / "artifacts")
    assert result.outcome == "success"
    assert conn.execute("SELECT observed_at FROM raw_observations").fetchone()[0] == saved_at
    assert json.loads(runs(conn)[0][3])["observed_at_basis"] == "file_mtime"


def test_explicit_observed_at_beats_the_file_mtime(conn, tmp_path):
    import os

    path = tmp_path / "listing.html"
    path.write_text(grailed_html(canonical=LISTING_URL), encoding="utf-8")
    os.utime(path, (0, 0))

    result = ingest_html_file(
        conn, path, observed_at=OBS, artifacts_root=tmp_path / "artifacts"
    )
    assert result.outcome == "success"
    assert conn.execute("SELECT observed_at FROM raw_observations").fetchone()[0] == OBS
    assert json.loads(runs(conn)[0][3])["observed_at_basis"] == "explicit"


def test_ingest_directory_processes_each_page_and_reports_per_file(conn, tmp_path):
    saved = tmp_path / "pages"
    saved.mkdir()
    (saved / "a.html").write_text(grailed_html(canonical=LISTING_URL), encoding="utf-8")
    second_url = "https://www.grailed.com/listings/57328985-dior-dior-mirror-jeans"
    (saved / "b.html").write_text(
        grailed_html(dict(GRAILED_LISTING, id=57328985, title="Dior Mirror Jeans")),
        encoding="utf-8",
    )
    (saved / "c.html").write_text(grailed_html(dict(GRAILED_LISTING, id=1)), encoding="utf-8")
    (saved / "notes.txt").write_text("ignored", encoding="utf-8")

    results = ingest_directory(
        conn,
        saved,
        url_map={"b.html": second_url},
        artifacts_root=tmp_path / "artifacts",
    )
    outcomes = [r.outcome for r in results]
    assert len(results) == 3
    assert outcomes[:2] == ["success", "success"]
    # c.html has no url argument, no sidecar and no canonical link.
    assert outcomes[2] == "error"
    assert counts(conn)["listing_snapshots"] == 2
    assert {r.listing_id for r in results if r.ok} == {"94381164", "57328985"}


def test_ingest_directory_on_a_missing_directory_returns_one_error(conn, tmp_path):
    results = ingest_directory(conn, tmp_path / "nope")
    assert [r.outcome for r in results] == ["error"]


# --- non-listing pages, degraded pages and validation failures ------------


VOGUE_URL = "https://www.vogue.com/fashion-shows/spring-2026-ready-to-wear/comme-des-garcons"
VOGUE_HTML = (
    "<html><head><title>Comme des Garcons Spring 2026 Ready-to-Wear</title></head>"
    "<body><h1>Comme des Garcons</h1><p>Collection review text.</p></body></html>"
)


def test_non_listing_page_is_stored_as_an_observation_only(conn, tmp_path):
    result = ingest_page(
        conn, HitlPage(url=VOGUE_URL, html=VOGUE_HTML, observed_at=OBS), artifacts_root=tmp_path
    )
    assert result.outcome == "success", result.message
    assert result.listing_id is None
    after = counts(conn)
    assert after["raw_observations"] == 1
    assert after["resale_listings"] == 0
    assert after["listing_snapshots"] == 0
    row = conn.execute(
        "SELECT source_record_type, source_record_id FROM raw_observations"
    ).fetchone()
    assert row[0] == "collection_review"
    # With no native listing id, the observation is its own record id
    # rather than a fabricated one.
    assert str(row[1]) == result.observation_id


def test_page_saved_without_the_hydration_payload_is_refused_not_guessed(conn, tmp_path):
    # A page the human saved before it hydrated has no status to read,
    # and status is never guessed, so the row is refused (step 14) and
    # the failure is audited instead of becoming a half-invented row.
    bare = (
        "<html><head><title>Palace Posh Knit Navy - Grailed</title></head>"
        "<body><p>page saved without the payload</p></body></html>"
    )
    result = ingest_page(
        conn, HitlPage(url=LISTING_URL, html=bare, observed_at=OBS), artifacts_root=tmp_path
    )
    assert result.outcome == "validation_failed"
    assert "status" in result.message
    after = counts(conn)
    assert after["capture_runs"] == 1
    assert after["raw_observations"] == 0
    assert after["listing_snapshots"] == 0


def test_listing_without_a_name_records_the_observation_without_listing_rows(conn, tmp_path):
    nameless = dict(GRAILED_LISTING, title=None)
    result = ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=grailed_html(nameless), observed_at=OBS),
        artifacts_root=tmp_path,
    )
    assert result.outcome == "success", result.message
    # resale_listings requires an item name; none is invented for it.
    assert "listing_rows_skipped_missing_key_or_name" in result.qa_flags
    after = counts(conn)
    assert after["raw_observations"] == 1
    assert after["resale_listings"] == 0
    assert after["listing_snapshots"] == 0


def test_row_failing_intake_validation_is_recorded_as_validation_failed(
    conn, tmp_path, monkeypatch
):
    from fmi.capture.adapters import ParsedObservation, get_adapter as real_get_adapter

    class BadStatusAdapter:
        SOURCE = "Grailed"
        ADAPTER_VERSION = "test"

        def parse(self, html, url, observed_at):
            row = dict(
                real_get_adapter("Grailed").parse(html, url, observed_at).intake_row
            )
            row["status"] = "for_sale"  # not a controlled value
            return ParsedObservation(intake_row=row, qa_flags=[])

    monkeypatch.setattr(hitl, "get_adapter", lambda source: BadStatusAdapter())
    result = ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=grailed_html(), observed_at=OBS),
        artifacts_root=tmp_path,
    )
    assert result.outcome == "validation_failed"
    assert "status" in result.message
    assert counts(conn)["raw_observations"] == 0
    capture_method, result_status, _source, manifest = runs(conn)[0]
    assert (capture_method, result_status) == ("manual_entry", "validation_failed")
    assert json.loads(manifest)["validation_errors"]


def test_adapter_crash_is_recorded_not_raised(conn, tmp_path, monkeypatch):
    class ExplodingAdapter:
        SOURCE = "Grailed"
        ADAPTER_VERSION = "test"

        def parse(self, html, url, observed_at):
            raise ValueError("selector drift")

    monkeypatch.setattr(hitl, "get_adapter", lambda source: ExplodingAdapter())
    result = ingest_page(
        conn,
        HitlPage(url=LISTING_URL, html=grailed_html(), observed_at=OBS),
        artifacts_root=tmp_path,
    )
    assert result.outcome == "validation_failed"
    assert "selector drift" in result.message
    assert counts(conn)["raw_observations"] == 0
    manifest = json.loads(runs(conn)[0][3])
    assert "selector drift" in manifest["parse_error"]
    # The evidence bundle survives so the row can be re-derived later
    # without asking the human to fetch the page again (step 17).
    assert (tmp_path / "Grailed" / "2026-07-24").is_dir()


# --- worklist -------------------------------------------------------------


class _FakeTarget:
    def __init__(self, url, why, last_success_at):
        self.url = url
        self.why = why
        self.last_success_at = last_success_at


class _FakeQueue:
    """Stand-in for a queue revision that renames candidates()."""

    last_call: dict = {}

    def __init__(self, conn):
        self.conn = conn

    def next_targets(self, source=None, limit=10):
        _FakeQueue.last_call = {"source": source, "limit": limit}
        rows = [
            {
                "url": LISTING_URL,
                "why": "never captured",
                "last_success_at": None,
                "source": "Grailed",
            },
            _FakeTarget(
                "https://www.grailed.com/listings/57328985-dior-dior-mirror-jeans",
                "stale: 31 days since last success",
                datetime(2026, 6, 23, tzinfo=timezone.utc),
            ),
        ]
        return rows[:limit]


@pytest.fixture()
def fake_queue_module(monkeypatch):
    import types

    module = types.ModuleType("fmi.capture.queue")
    module.FetchQueue = _FakeQueue
    monkeypatch.setitem(sys.modules, "fmi.capture.queue", module)
    return module


def test_next_targets_returns_the_human_worklist_in_priority_order(conn, fake_queue_module):
    targets = next_targets(conn, source="Grailed", limit=5)
    assert _FakeQueue.last_call == {"source": "Grailed", "limit": 5}
    assert [t["url"] for t in targets] == [
        LISTING_URL,
        "https://www.grailed.com/listings/57328985-dior-dior-mirror-jeans",
    ]
    assert targets[0]["why"] == "never captured"
    assert targets[0]["last_success_at"] is None
    assert targets[1]["why"].startswith("stale")
    assert targets[1]["last_success_at"] == datetime(2026, 6, 23, tzinfo=timezone.utc)
    # Every target carries a source so the human knows which site to open.
    assert {t["source"] for t in targets} == {"Grailed"}


def test_next_targets_honors_the_limit(conn, fake_queue_module):
    assert len(next_targets(conn, limit=1)) == 1


def test_next_targets_is_empty_without_the_queue_module(conn, monkeypatch):
    # Setting the entry to None makes the import raise ImportError.
    monkeypatch.setitem(sys.modules, "fmi.capture.queue", None)
    assert next_targets(conn) == []


def test_next_targets_reads_the_real_fetch_queue_frontier(conn):
    import fmi.capture.queue as queue_module
    queue = queue_module.FetchQueue(conn)
    hub = "https://www.grailed.com/designers/palace"
    queue.enqueue("Grailed", LISTING_URL, "item", entity_hint="Palace", priority=1.0)
    queue.enqueue("Grailed", hub, "hub", entity_hint="Palace", priority=9.0)

    targets = next_targets(conn, source="Grailed", limit=10)
    assert [t["url"] for t in targets] == [hub, LISTING_URL]
    for target in targets:
        # The queue row's own id rides along so the caller that ingests
        # the page can close the row it came from.
        assert target["queue_id"]
        assert target["source"] == "Grailed"
        assert target["last_success_at"] is None
        assert "never captured" in target["why"]
    assert "hub page" in targets[0]["why"]
    assert "priority 9" in targets[0]["why"]

    # Peeking must not claim: the rows stay pending for the human.
    states = {
        url: state
        for url, state in conn.execute("SELECT url, state FROM capture_queue").fetchall()
    }
    assert states == {LISTING_URL: "pending", hub: "pending"}


def test_next_targets_filters_by_source(conn):
    import fmi.capture.queue as queue_module
    queue = queue_module.FetchQueue(conn)
    queue.enqueue("Grailed", LISTING_URL, "item")
    queue.enqueue("GOAT", "https://www.goat.com/sneakers/air-jordan-1", "item")

    assert [t["url"] for t in next_targets(conn, source="GOAT")] == [
        "https://www.goat.com/sneakers/air-jordan-1"
    ]
    assert len(next_targets(conn)) == 2


# --- module contract ------------------------------------------------------


def test_capture_method_is_the_controlled_manual_entry_value():
    from fmi.vocab.controlled_values import CaptureMethod

    assert hitl.HITL_CAPTURE_METHOD == CaptureMethod.MANUAL_ENTRY.value


def test_every_known_host_has_both_an_adapter_and_a_scope_entry():
    from fmi.capture.adapters import ADAPTERS

    for host, source in hitl.SOURCE_BY_HOST.items():
        assert source in ADAPTERS, f"{host} maps to unknown adapter {source!r}"
        assert hitl.HITL_SCOPE_REGISTRY[host] == "public_page_permitted"
