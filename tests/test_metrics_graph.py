"""Populated-data correctness tests for the language and graph metrics.

Covers the metrics that read cultural documents, entity links and
relationships rather than listings and sales: term momentum, term
diffusion, controversy-to-adoption lag and influence centrality. Each
test proves the metric both computes the intended value AND respects the
$as_of cutoff (later evidence never leaks into an earlier signal).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from fmi.db import qmark
from fmi.db.connection import connect
from fmi.metrics.definitions import REGISTRY, default_params

ENTITY = str(uuid.uuid4())
OTHER = str(uuid.uuid4())


def _ts(y, m, d):
    return datetime(y, m, d, 12, 0, 0, tzinfo=timezone.utc)


def _run(conn, name, as_of, **overrides):
    metric = REGISTRY[name]
    binds = default_params(metric, as_of=as_of.isoformat(), **overrides)
    # qmark.fetch_rows is the production execution path: it threads the
    # name-keyed binds into the template's positional qmark placeholders.
    return qmark.fetch_rows(conn, metric.sql_template, binds)


@pytest.fixture()
def conn():
    c = connect(":memory:", apply_schema=True)
    c.execute(
        "INSERT INTO fashion_entities (entity_id, entity_type, canonical_name) "
        "VALUES (?, 'brand', 'Subject'), (?, 'brand', 'Object')",
        [ENTITY, OTHER],
    )
    yield c
    c.close()


def _doc(conn, doc_id, source, published_at, entity_id=ENTITY):
    # document_id is a UUID column; derive a stable UUID from the label so
    # the entity_links join (source_object_id = document_id) lines up.
    document_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"doc:{doc_id}"))
    conn.execute(
        "INSERT INTO cultural_documents (document_id, source, canonical_url, "
        "retrieved_at, document_type, temporal_role, text_path, published_at) "
        "VALUES (?, ?, ?, ?, 'news', 'contemporaneous', ?, ?)",
        [document_uuid, source, f"https://x/{doc_id}", published_at,
         f"/local/{doc_id}.txt", published_at],
    )
    conn.execute(
        "INSERT INTO entity_links (link_id, source_object_type, "
        "source_object_id, entity_id, link_method, confidence) "
        "VALUES (?, 'document', ?, ?, 'llm', 0.9)",
        [str(uuid.uuid4()), document_uuid, entity_id],
    )


def _rel(conn, predicate, valid_from, confidence=0.8, subject=ENTITY, obj=OTHER,
         valid_to=None):
    conn.execute(
        "INSERT INTO fashion_relationships (relationship_id, subject_entity_id, "
        "predicate, object_entity_id, evidence_id, confidence, valid_from, "
        "valid_to) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [str(uuid.uuid4()), subject, predicate, obj, str(uuid.uuid4()),
         confidence, valid_from, valid_to],
    )


# --- term momentum ----------------------------------------------------------


def test_term_momentum_fuses_channels_and_ignores_future(conn):
    # Recent burst across two channels, all strictly before the 06-10 cutoff.
    for i in range(4):
        _doc(conn, f"v{i}", "vogue", _ts(2026, 6, 6 + i))  # 06-06..06-09
    for i in range(2):
        _doc(conn, f"r{i}", "reddit", _ts(2026, 6, 8 + i))  # 06-08..06-09
    # Older baseline mentions in vogue.
    _doc(conn, "old1", "vogue", _ts(2026, 5, 15))
    # A future burst that must NOT influence the 06-10 signal.
    for i in range(9):
        _doc(conn, f"future{i}", "vogue", _ts(2026, 6, 20 + i))

    rows = _run(conn, "Term momentum", _ts(2026, 6, 10), alpha=0.3, baseline_days=60)
    fused = [r for r in rows if r["channel_level"] == 1 and str(r["entity_id"]) == ENTITY]
    channels = {
        r["channel"]: r
        for r in rows
        if r["channel_level"] == 0 and str(r["entity_id"]) == ENTITY
    }
    assert fused, "a fused per-entity row must exist"
    assert set(channels) == {"vogue", "reddit"}
    # Sample counts must exclude the future documents (only pre-cutoff docs).
    assert channels["vogue"]["sample_count"] == 5  # 4 recent + 1 old, no future
    assert channels["reddit"]["sample_count"] == 2


def test_term_momentum_future_only_yields_no_signal(conn):
    for i in range(5):
        _doc(conn, f"f{i}", "vogue", _ts(2026, 7, 1 + i))
    rows = _run(conn, "Term momentum", _ts(2026, 6, 10), baseline_days=60)
    mine = [r for r in rows if str(r["entity_id"]) == ENTITY]
    assert mine == []


# --- term diffusion ---------------------------------------------------------


def test_term_diffusion_share_of_channels(conn):
    # Current window (last 30d before 06-30): three channels mention entity.
    _doc(conn, "c1", "vogue", _ts(2026, 6, 20))
    _doc(conn, "c2", "reddit", _ts(2026, 6, 21))
    _doc(conn, "c3", "hypebeast", _ts(2026, 6, 22))
    # Prior window (30-60d before): one channel.
    _doc(conn, "p1", "vogue", _ts(2026, 5, 25))
    # A fourth channel exists in the universe but never mentions the entity.
    _doc(conn, "n1", "grailed-blog", _ts(2026, 6, 20), entity_id=OTHER)

    rows = _run(conn, "Term diffusion", _ts(2026, 6, 30), window_days=30)
    mine = next(r for r in rows if str(r["entity_id"]) == ENTITY)
    assert mine["channels_current"] == 3
    assert mine["channels_prior"] == 1
    assert mine["total_channels"] == 4  # includes the non-mentioning channel
    assert mine["diffusion_share"] == pytest.approx(3 / 4)
    assert mine["adoption_rate_change"] == pytest.approx((3 - 1) / 4)


# --- influence centrality ---------------------------------------------------


def test_influence_centrality_only_counts_valid_edges(conn):
    _rel(conn, "influences", valid_from=_ts(2026, 1, 1), confidence=0.8)
    _rel(conn, "references", valid_from=_ts(2026, 2, 1), confidence=0.5,
         subject=OTHER, obj=ENTITY)
    # An edge that only becomes valid AFTER the cutoff must not count.
    _rel(conn, "influences", valid_from=_ts(2026, 12, 1), confidence=0.9)
    # An edge already expired before the cutoff must not count.
    _rel(conn, "influences", valid_from=_ts(2025, 1, 1), confidence=0.7,
         valid_to=_ts(2025, 6, 1))

    rows = _run(conn, "Influence centrality", _ts(2026, 6, 10))
    mine = next(r for r in rows if str(r["entity_id"]) == ENTITY)
    # 0.8 (out) + 0.5 (in) only; future and expired edges excluded.
    assert mine["influence_centrality"] == pytest.approx(1.3)
    assert mine["out_degree"] == 1
    assert mine["in_degree"] == 1


# --- controversy to adoption lag -------------------------------------------


def test_controversy_to_adoption_lag_measures_interval(conn):
    # Controversy onset at 05-01.
    _rel(conn, "controversial_for", valid_from=_ts(2026, 5, 1))
    # Adoption: >= 3 mentions sustained; the trailing count reaches 3 on 06-03.
    _doc(conn, "m1", "vogue", _ts(2026, 6, 1))
    _doc(conn, "m2", "reddit", _ts(2026, 6, 2))
    _doc(conn, "m3", "hypebeast", _ts(2026, 6, 3))

    rows = _run(
        conn,
        "Controversy-to-adoption lag",
        _ts(2026, 7, 1),
        sustain_days=7,
        adoption_threshold=3,
    )
    mine = next(r for r in rows if str(r["entity_id"]) == ENTITY)
    # 05-01 to 06-03 is 33 days.
    assert mine["controversy_to_adoption_lag_days"] == 33


def _capture(conn):
    cap = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO capture_runs (capture_id, source, capture_method, "
        "started_at, access_basis, result_status) VALUES (?, 'grailed', "
        "'playwright_page', ?, 'public_page_permitted', 'success')",
        [cap, _ts(2026, 1, 1)],
    )
    return cap


def _observation(conn, cap, observed_at):
    obs = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO raw_observations (observation_id, capture_id, "
        "source_record_id, source_record_type, observed_at, content_sha256) "
        "VALUES (?, ?, ?, 'listing', ?, ?)",
        [obs, cap, "L1", observed_at, "0" * 64],
    )
    return obs


def _evidence(conn, observation_id):
    ev = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO evidence_spans (evidence_id, observation_or_document_id, "
        "quoted_text, confidence) VALUES (?, ?, 'collection code', 0.7)",
        [ev, observation_id],
    )
    return ev


def _collection_link(conn, collection_id, method, evidence_id=None,
                     object_id="grailed:L1"):
    conn.execute(
        "INSERT INTO entity_links (link_id, source_object_type, "
        "source_object_id, entity_id, link_method, confidence, evidence_id) "
        "VALUES (?, 'listing', ?, ?, ?, 0.8, ?)",
        [str(uuid.uuid4()), object_id, collection_id, method, evidence_id],
    )


def test_collection_attribution_gates_observation_backed_evidence(conn):
    collection = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO fashion_entities (entity_id, entity_type, canonical_name) "
        "VALUES (?, 'collection', 'Rick Owens FW04')",
        [collection],
    )
    cap = _capture(conn)
    # Evidence captured AFTER the as-of cutoff must not admit its link.
    future_obs = _observation(conn, cap, _ts(2026, 6, 20))
    future_ev = _evidence(conn, future_obs)
    _collection_link(conn, collection, "embedding", future_ev,
                     object_id="grailed:L1")
    # Evidence captured BEFORE the cutoff admits its link.
    past_obs = _observation(conn, cap, _ts(2026, 5, 1))
    past_ev = _evidence(conn, past_obs)
    _collection_link(conn, collection, "embedding", past_ev,
                     object_id="grailed:L2")
    # An exact-id link needs no evidence and is always admitted.
    _collection_link(conn, collection, "exact_id", None,
                     object_id="grailed:L3")

    rows = _run(conn, "Collection attribution", _ts(2026, 6, 10))
    objects = {r["source_object_id"] for r in rows}
    assert "grailed:L2" in objects  # past observation evidence
    assert "grailed:L3" in objects  # exact-id, no evidence needed
    # The future-observation-backed link must be excluded (no lookahead).
    assert "grailed:L1" not in objects
    # Controversy onset is AFTER the cutoff: no lag can be computed at 05-15.
    _rel(conn, "controversial_for", valid_from=_ts(2026, 6, 1))
    _doc(conn, "m1", "vogue", _ts(2026, 5, 2))
    _doc(conn, "m2", "reddit", _ts(2026, 5, 3))
    _doc(conn, "m3", "hypebeast", _ts(2026, 5, 4))
    rows = _run(
        conn,
        "Controversy-to-adoption lag",
        _ts(2026, 5, 15),
        sustain_days=7,
        adoption_threshold=3,
    )
    assert [r for r in rows if str(r["entity_id"]) == ENTITY] == []
