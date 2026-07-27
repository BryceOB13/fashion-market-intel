"""Tests for the DuckDB fetch queue (Collection Standard steps 12, 13, 15)."""

from datetime import datetime, timedelta, timezone

import duckdb
import pytest

from fmi.capture import freshness
from fmi.capture.queue import (
    CLAIMABLE_STATES,
    STATES,
    FetchQueue,
    QueueError,
)

NOW = datetime(2026, 7, 26, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def conn():
    connection = duckdb.connect(":memory:")
    yield connection
    connection.close()


@pytest.fixture()
def queue(conn):
    return FetchQueue(conn)


def seed(queue, count=3, source="grailed", kind="item", start=0):
    ids = []
    for i in range(count):
        ids.append(
            queue.enqueue(
                source,
                f"https://{source}.test/{kind}/{start + i}",
                kind,
                priority=float(start + i),
                now=NOW,
            )
        )
    return ids


# ---- table creation and enqueue -----------------------------------


def test_tables_are_created_idempotently(conn):
    FetchQueue(conn)
    FetchQueue(conn)  # second construction must not fail
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM information_schema.tables"
        ).fetchall()
    }
    assert {"capture_queue", "capture_queue_attempts"} <= tables


def test_enqueue_is_idempotent_on_url(queue):
    first = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    second = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    assert first == second
    assert queue.stats()["total"] == 1


def test_enqueue_refreshes_priority_upward_only(queue):
    queue.enqueue("grailed", "https://g.test/a", "item", priority=1.0, now=NOW)
    queue.enqueue("grailed", "https://g.test/a", "item", priority=5.0, now=NOW)
    assert queue.get_by_url("https://g.test/a")["priority"] == 5.0
    queue.enqueue("grailed", "https://g.test/a", "item", priority=2.0, now=NOW)
    assert queue.get_by_url("https://g.test/a")["priority"] == 5.0


def test_enqueue_does_not_reset_existing_row_history(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", priority=1.0, now=NOW)
    queue.claim(now=NOW)
    queue.fail(queue_id, "timeout", now=NOW)
    before = queue.get(queue_id)
    queue.enqueue("grailed", "https://g.test/a", "item", priority=9.0, now=NOW)
    after = queue.get(queue_id)
    assert after["attempts"] == before["attempts"] == 1
    assert after["state"] == "failed"
    assert after["next_eligible_at"] == before["next_eligible_at"]
    assert after["priority"] == 9.0


def test_enqueue_stores_the_planning_fields(queue):
    queue_id = queue.enqueue(
        "vestiaire",
        "https://v.test/hub",
        "hub",
        entity_hint="rick-owens",
        priority=12.5,
        now=NOW,
    )
    row = queue.get(queue_id)
    assert row["source"] == "vestiaire"
    assert row["url_kind"] == "hub"
    assert row["entity_hint"] == "rick-owens"
    assert row["priority"] == 12.5
    assert row["state"] == "pending"
    assert row["attempts"] == 0
    assert row["created_at"] == NOW
    assert row["next_eligible_at"] == NOW
    assert row["unchanged_streak"] == 0


def test_enqueue_validates_inputs(queue):
    with pytest.raises(QueueError, match="url_kind"):
        queue.enqueue("grailed", "https://g.test/a", "listing")
    with pytest.raises(QueueError, match="source"):
        queue.enqueue("", "https://g.test/a", "item")
    with pytest.raises(QueueError, match="url"):
        queue.enqueue("grailed", "  ", "item")


def test_enqueue_many_reports_what_it_did(queue):
    rows = [
        {"source": "grailed", "url": "https://g.test/1", "url_kind": "item", "priority": 1.0},
        {"source": "grailed", "url": "https://g.test/2", "url_kind": "hub", "priority": 2.0},
    ]
    assert queue.enqueue_many(rows, now=NOW) == {
        "inserted": 2,
        "priority_raised": 0,
        "unchanged": 0,
    }
    rows[0]["priority"] = 9.0
    assert queue.enqueue_many(rows, now=NOW) == {
        "inserted": 0,
        "priority_raised": 1,
        "unchanged": 1,
    }
    assert queue.stats()["total"] == 2


# ---- claim --------------------------------------------------------


def test_claim_returns_highest_priority_first(queue):
    seed(queue, count=5)
    claimed = queue.claim(limit=3, now=NOW)
    assert [row["priority"] for row in claimed] == [4.0, 3.0, 2.0]
    assert all(row["state"] == "in_flight" for row in claimed)


def test_claim_is_atomic_two_sequential_claims_never_overlap(queue):
    seed(queue, count=6)
    first = queue.claim(limit=3, now=NOW)
    second = queue.claim(limit=3, now=NOW)
    first_ids = {row["queue_id"] for row in first}
    second_ids = {row["queue_id"] for row in second}
    assert len(first_ids) == len(second_ids) == 3
    assert first_ids.isdisjoint(second_ids)
    assert queue.claim(limit=3, now=NOW) == []
    assert queue.stats()["in_flight"] == 6


def test_claim_marks_in_flight_and_stamps_the_attempt(queue):
    seed(queue, count=1)
    claimed = queue.claim(now=NOW)
    row = queue.get(claimed[0]["queue_id"])
    assert row["state"] == "in_flight"
    assert row["last_attempt_at"] == NOW
    # claim does not count as an attempt; only fail() does.
    assert row["attempts"] == 0


def test_claim_respects_next_eligible_at(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    queue.claim(now=NOW)
    queue.fail(queue_id, "timeout", now=NOW)
    assert queue.claim(now=NOW) == []
    later = NOW + timedelta(minutes=queue.backoff_minutes(1) + 1)
    assert [row["queue_id"] for row in queue.claim(now=later)] == [queue_id]


def test_claim_only_takes_claimable_states(queue):
    ids = seed(queue, count=4)
    queue.claim(limit=4, now=NOW)
    queue.complete(ids[0], now=NOW)
    queue.fail(ids[1], "5xx", now=NOW)
    queue.fail(ids[2], "403 challenge", blocked=True, now=NOW)
    queue.skip(ids[3], "robots disallow", now=NOW)
    far_future = NOW + timedelta(days=365)
    claimable = {row["queue_id"] for row in queue.claim(limit=10, now=far_future)}
    assert claimable == {ids[1]}
    assert set(CLAIMABLE_STATES) == {"pending", "failed"}


def test_claim_can_be_scoped_to_one_source(queue):
    seed(queue, count=2, source="grailed")
    seed(queue, count=2, source="goat")
    claimed = queue.claim(source="goat", limit=10, now=NOW)
    assert {row["source"] for row in claimed} == {"goat"}
    assert len(claimed) == 2


def test_claim_limit_zero_returns_nothing(queue):
    seed(queue, count=2)
    assert queue.claim(limit=0, now=NOW) == []


# ---- complete and the freshness curve -----------------------------


def test_complete_schedules_the_next_visit_from_the_freshness_policy(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    queue.claim(now=NOW)
    row = queue.complete(queue_id, content_sha256="a" * 64, now=NOW)
    assert row["state"] == "done"
    assert row["last_success_at"] == NOW
    assert row["last_status"] == "ok"
    assert row["last_content_sha256"] == "a" * 64
    assert row["unchanged_streak"] == 0
    assert row["next_eligible_at"] == NOW + timedelta(
        hours=freshness.DEFAULT_BASE_HOURS["item"]
    )


def test_unchanged_captures_back_off_geometrically(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    base = freshness.DEFAULT_BASE_HOURS["item"]
    intervals = []
    moment = NOW
    for _ in range(4):
        queue.requeue_due(now=moment)
        queue.claim(now=moment)
        row = queue.complete(queue_id, content_sha256="a" * 64, unchanged=True, now=moment)
        intervals.append((row["next_eligible_at"] - moment).total_seconds() / 3600.0)
        moment = row["next_eligible_at"]
    assert intervals[0] == base * 2  # streak 1 after the first unchanged capture
    assert intervals == [
        min(base * 2**streak, freshness.DEFAULT_MAX_HOURS["item"])
        for streak in range(1, 5)
    ]
    assert queue.get(queue_id)["unchanged_streak"] == 4


def test_same_content_hash_counts_as_unchanged_without_the_flag(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    queue.claim(now=NOW)
    queue.complete(queue_id, content_sha256="a" * 64, now=NOW)
    row = queue.complete(queue_id, content_sha256="a" * 64, now=NOW)
    assert row["unchanged_streak"] == 1
    assert row["last_status"] == "unchanged"


def test_changed_content_resets_the_streak_to_the_floor(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    queue.claim(now=NOW)
    queue.complete(queue_id, content_sha256="a" * 64, unchanged=True, now=NOW)
    queue.complete(queue_id, content_sha256="a" * 64, unchanged=True, now=NOW)
    assert queue.get(queue_id)["unchanged_streak"] == 2
    row = queue.complete(queue_id, content_sha256="b" * 64, now=NOW)
    assert row["unchanged_streak"] == 0
    assert row["next_eligible_at"] == NOW + timedelta(
        hours=freshness.DEFAULT_BASE_HOURS["item"]
    )


def test_hub_rows_use_the_hub_curve(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/hub", "hub", now=NOW)
    queue.claim(now=NOW)
    row = queue.complete(queue_id, now=NOW)
    assert row["next_eligible_at"] == NOW + timedelta(
        hours=freshness.DEFAULT_BASE_HOURS["hub"]
    )


def test_requeue_due_promotes_done_rows_whose_time_has_come(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    queue.claim(now=NOW)
    row = queue.complete(queue_id, now=NOW)
    assert queue.requeue_due(now=NOW) == 0
    assert queue.requeue_due(now=row["next_eligible_at"]) == 1
    assert queue.get(queue_id)["state"] == "pending"


def test_complete_on_an_unknown_row_raises(queue):
    with pytest.raises(QueueError, match="no capture_queue row"):
        queue.complete("00000000-0000-0000-0000-000000000000")


# ---- failure, backoff, blocking -----------------------------------


def test_backoff_is_monotonic_and_capped(queue):
    delays = [queue.backoff_minutes(n) for n in range(1, 12)]
    assert delays[0] == queue.backoff_base_minutes
    for previous, current in zip(delays, delays[1:]):
        assert current >= previous
    doubling = delays[: delays.index(queue.backoff_cap_minutes)]
    for previous, current in zip(doubling, doubling[1:]):
        assert current == pytest.approx(previous * 2)
    assert max(delays) == queue.backoff_cap_minutes
    assert queue.backoff_minutes(10_000) == queue.backoff_cap_minutes
    assert queue.backoff_minutes(0) == queue.backoff_minutes(1)


def test_blocked_backoff_starts_further_out_and_shares_the_cap(queue):
    assert queue.backoff_minutes(1, blocked=True) > queue.backoff_minutes(1)
    assert queue.backoff_minutes(1, blocked=True) == queue.blocked_base_minutes
    assert queue.backoff_minutes(50, blocked=True) == queue.backoff_cap_minutes


def test_fail_defers_the_row_on_the_backoff_curve(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    queue.claim(now=NOW)
    first = queue.fail(queue_id, "read timeout", now=NOW)
    assert first["state"] == "failed"
    assert first["attempts"] == 1
    assert first["last_status"] == "failed"
    assert "read timeout" in first["notes"]
    assert first["next_eligible_at"] == NOW + timedelta(minutes=queue.backoff_minutes(1))
    second = queue.fail(queue_id, "read timeout", now=NOW)
    assert second["attempts"] == 2
    assert second["next_eligible_at"] == NOW + timedelta(minutes=queue.backoff_minutes(2))
    assert second["next_eligible_at"] > first["next_eligible_at"]


def test_blocked_route_is_a_stop_condition(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    queue.claim(now=NOW)
    row = queue.fail(queue_id, "cloudflare challenge", blocked=True, now=NOW)
    assert row["state"] == "blocked"
    # Never handed out again automatically, however long we wait.
    assert queue.claim(now=NOW + timedelta(days=3650)) == []
    assert queue.claim(source="grailed", now=NOW + timedelta(days=3650)) == []


def test_unblock_is_the_only_way_back_and_is_recorded(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    queue.claim(now=NOW)
    queue.fail(queue_id, "cloudflare challenge", blocked=True, now=NOW)
    row = queue.unblock(queue_id, "human will browse this in their own session", now=NOW)
    assert row["state"] == "pending"
    assert row["attempts"] == 0
    assert "unblocked by human" in row["notes"]
    assert [r["queue_id"] for r in queue.claim(now=NOW)] == [queue_id]


def test_skip_retires_a_row_with_an_audit_trail(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/admin", "item", now=NOW)
    row = queue.skip(queue_id, "robots.txt disallows /admin", now=NOW)
    assert row["state"] == "skipped"
    assert "robots.txt disallows /admin" in row["notes"]
    assert queue.claim(now=NOW + timedelta(days=30)) == []


def test_notes_stay_bounded(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    for _ in range(60):
        queue.fail(queue_id, "x" * 200, now=NOW)
    assert len(queue.get(queue_id)["notes"]) <= 2000


# ---- stale in flight ----------------------------------------------


def test_release_stale_in_flight_recovers_a_crashed_run(queue):
    ids = seed(queue, count=2)
    queue.claim(limit=2, now=NOW)
    assert queue.release_stale_in_flight(60, now=NOW + timedelta(minutes=30)) == 0
    released = queue.release_stale_in_flight(60, now=NOW + timedelta(minutes=90))
    assert released == 2
    rows = [queue.get(i) for i in ids]
    assert {row["state"] for row in rows} == {"pending"}
    assert all(row["attempts"] == 0 for row in rows)
    assert all("released from in_flight" in row["notes"] for row in rows)
    later = NOW + timedelta(minutes=90)
    assert len(queue.claim(limit=2, now=later)) == 2


def test_release_does_not_touch_rows_still_working(queue):
    seed(queue, count=1)
    queue.claim(now=NOW)
    assert queue.release_stale_in_flight(60, now=NOW + timedelta(minutes=5)) == 0
    assert queue.stats()["in_flight"] == 1


# ---- stats and candidates -----------------------------------------


def test_stats_zero_fills_every_state(queue):
    stats = queue.stats()
    assert set(stats) == set(STATES) | {"total"}
    assert stats["total"] == 0
    ids = seed(queue, count=3)
    queue.claim(limit=3, now=NOW)
    queue.complete(ids[0], now=NOW)
    queue.fail(ids[1], "boom", now=NOW)
    stats = queue.stats()
    assert stats == {
        "pending": 0,
        "in_flight": 1,
        "done": 1,
        "failed": 1,
        "blocked": 0,
        "skipped": 0,
        "total": 3,
    }


def test_candidates_previews_without_claiming(queue):
    seed(queue, count=3)
    preview = queue.candidates(now=NOW)
    assert [row["priority"] for row in preview] == [2.0, 1.0, 0.0]
    assert queue.stats()["pending"] == 3
    assert len(queue.claim(limit=3, now=NOW)) == 3


def test_candidates_feed_plan_budget(queue):
    seed(queue, count=3, source="grailed")
    seed(queue, count=3, source="goat")
    selected, dropped = freshness.plan_budget(
        queue.candidates(now=NOW), max_pages=4, per_source_cap=2
    )
    assert len(selected) == 4
    assert len(dropped) == 2
    assert {row["reason"] for row in dropped} == {"per_source_cap"}


# ---- circuit breaker ----------------------------------------------


def test_circuit_opens_after_n_blocks_and_suppresses_claims(queue, caplog):
    ids = seed(queue, count=queue.circuit_threshold + 2, source="grailed")
    for index in range(queue.circuit_threshold):
        queue.claim(source="grailed", limit=1, now=NOW)
        assert queue.circuit_open("grailed", now=NOW) is (
            index >= queue.circuit_threshold
        )
        queue.fail(ids[-1 - index], "403 challenge", blocked=True, now=NOW)
    assert queue.consecutive_blocks("grailed") == queue.circuit_threshold
    assert queue.circuit_open("grailed", now=NOW) is True
    with caplog.at_level("WARNING"):
        assert queue.claim(source="grailed", limit=5, now=NOW) == []
    assert "circuit breaker open" in caplog.text
    assert queue.open_circuits(now=NOW) == ["grailed"]


def test_open_circuit_does_not_starve_other_sources(queue, caplog):
    blocked_ids = seed(queue, count=queue.circuit_threshold, source="grailed")
    seed(queue, count=2, source="goat", start=100)
    for queue_id in blocked_ids:
        queue.fail(queue_id, "403", blocked=True, now=NOW)
    assert queue.circuit_open("grailed", now=NOW) is True
    with caplog.at_level("WARNING"):
        claimed = queue.claim(limit=10, now=NOW)
    assert {row["source"] for row in claimed} == {"goat"}
    assert "grailed" in caplog.text


def test_one_good_outcome_closes_the_circuit(queue):
    ids = seed(queue, count=queue.circuit_threshold + 1, source="grailed")
    for queue_id in ids[: queue.circuit_threshold]:
        queue.fail(queue_id, "403", blocked=True, now=NOW)
    assert queue.circuit_open("grailed", now=NOW) is True
    queue.complete(ids[-1], now=NOW)
    assert queue.consecutive_blocks("grailed") == 0
    assert queue.circuit_open("grailed", now=NOW) is False


def test_a_non_blocked_failure_also_breaks_the_block_streak(queue):
    ids = seed(queue, count=queue.circuit_threshold + 1, source="grailed")
    for queue_id in ids[: queue.circuit_threshold]:
        queue.fail(queue_id, "403", blocked=True, now=NOW)
    queue.fail(ids[-1], "500", now=NOW)
    assert queue.consecutive_blocks("grailed") == 0
    assert queue.circuit_open("grailed", now=NOW) is False


def test_circuit_closes_after_the_cooldown_to_allow_one_probe(queue):
    ids = seed(queue, count=queue.circuit_threshold, source="grailed")
    for queue_id in ids:
        queue.fail(queue_id, "403", blocked=True, now=NOW)
    assert queue.circuit_open("grailed", now=NOW + timedelta(minutes=1)) is True
    after = NOW + queue.circuit_cooldown + timedelta(minutes=1)
    assert queue.circuit_open("grailed", now=after) is False


def test_below_threshold_blocks_do_not_open_the_circuit(queue):
    ids = seed(queue, count=queue.circuit_threshold - 1, source="grailed")
    for queue_id in ids:
        queue.fail(queue_id, "403", blocked=True, now=NOW)
    assert queue.circuit_open("grailed", now=NOW) is False
    assert queue.open_circuits(now=NOW) == []


def test_record_outcome_tracks_attempts_without_a_queue_row(queue):
    """A robots read that came back unknown is a blocked outcome for the source."""
    for _ in range(queue.circuit_threshold):
        queue.record_outcome("depop", "blocked", reason="robots.txt unknown: host blocking", now=NOW)
    assert queue.circuit_open("depop", now=NOW) is True
    recent = queue.recent_outcomes("depop")
    assert len(recent) == queue.circuit_threshold
    assert recent[0]["outcome"] == "blocked"
    assert "host blocking" in recent[0]["reason"]


def test_record_outcome_rejects_unknown_outcomes(queue):
    with pytest.raises(QueueError, match="outcome"):
        queue.record_outcome("grailed", "maybe")


def test_prune_attempts_keeps_the_breaker_window(queue):
    for _ in range(40):
        queue.record_outcome("grailed", "failed", now=NOW)
    for _ in range(queue.circuit_threshold):
        queue.record_outcome("grailed", "blocked", now=NOW)
    for _ in range(20):
        queue.record_outcome("goat", "ok", now=NOW)

    removed = queue.prune_attempts(keep_per_source=10)
    assert removed == 45  # grailed 45 -> 10, goat 20 -> 10
    assert len(queue.recent_outcomes("grailed", limit=100)) == 10
    assert len(queue.recent_outcomes("goat", limit=100)) == 10
    # Pruning is per source, so a quiet source is not consumed by a busy one.
    assert {row["outcome"] for row in queue.recent_outcomes("goat", limit=100)} == {"ok"}
    # The breaker still sees the same picture after pruning.
    assert queue.consecutive_blocks("grailed") == queue.circuit_threshold
    assert queue.circuit_open("grailed", now=NOW) is True


def test_prune_refuses_to_blind_the_breaker(queue):
    with pytest.raises(QueueError, match="circuit_threshold"):
        queue.prune_attempts(keep_per_source=queue.circuit_threshold - 1)


def test_circuit_can_be_disabled(conn):
    queue = FetchQueue(conn, circuit_threshold=0)
    ids = seed(queue, count=3, source="grailed")
    for queue_id in ids:
        queue.fail(queue_id, "403", blocked=True, now=NOW)
    assert queue.circuit_open("grailed", now=NOW) is False


# ---- timestamp hygiene --------------------------------------------


def test_naive_now_is_rejected(queue):
    with pytest.raises(QueueError, match="timezone aware"):
        queue.enqueue("grailed", "https://g.test/a", "item", now=datetime(2026, 7, 26))


def test_timestamps_round_trip_as_utc(queue):
    queue_id = queue.enqueue("grailed", "https://g.test/a", "item", now=NOW)
    row = queue.get(queue_id)
    for column in ("created_at", "next_eligible_at"):
        assert row[column].tzinfo is not None
        assert row[column] == NOW
        assert row[column].utcoffset() == timedelta(0)
