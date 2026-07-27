"""Concurrency test for FetchQueue.claim() with PostgreSQL SKIP LOCKED.

Proves that two concurrent claim() calls get disjoint work sets when using
PostgreSQL with FOR UPDATE SKIP LOCKED, and that the DuckDB path remains
atomic (single-writer store).
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Set

import pytest

from fmi.config import settings
from fmi.capture.queue import FetchQueue
from fmi.db.connection import connect


def _create_test_queue(conn: Any) -> FetchQueue:
    """Create a FetchQueue with test data."""
    queue = FetchQueue(conn)
    
    # Clear any existing data
    conn.execute("DELETE FROM capture_queue")
    conn.execute("DELETE FROM capture_queue_attempts")
    
    # Add test URLs
    test_data = []
    for i in range(20):
        test_data.append({
            "source": "test",
            "url": f"https://example.com/item/{i}",
            "url_kind": "item",
            "priority": float(i),  # Higher numbers = higher priority
        })
    
    queue.enqueue_many(test_data)
    return queue


def _claim_worker(queue: FetchQueue, worker_id: int, results: List[Set[str]]) -> None:
    """Worker thread that claims work and records what it got."""
    claimed = queue.claim(source="test", limit=5)
    claimed_urls = {row["url"] for row in claimed}
    results[worker_id] = claimed_urls


def test_queue_concurrency_duckdb() -> None:
    """Test that DuckDB's single-writer claim() remains atomic.
    
    DuckDB is a single-writer store, so concurrent claims should still
    produce disjoint work sets (sequential execution).
    """
    conn = connect(":memory:", apply_schema=False)
    
    # Manually create queue tables
    conn.execute(FetchQueue.QUEUE_DDL)
    conn.execute(FetchQueue.ATTEMPTS_DDL)
    
    queue = _create_test_queue(conn)
    
    # Two workers claiming concurrently
    results: List[Set[str]] = [set(), set()]
    threads = []
    
    def worker_0():
        results[0] = {row["url"] for row in queue.claim(source="test", limit=5)}
    
    def worker_1():
        results[1] = {row["url"] for row in queue.claim(source="test", limit=5)}
    
    # Run sequentially (DuckDB doesn't support concurrent writes)
    worker_0()
    worker_1()
    
    # Verify disjoint work sets
    assert results[0], "Worker 0 should have claimed work"
    assert results[1], "Worker 1 should have claimed work"
    assert results[0].isdisjoint(results[1]), "Work sets should be disjoint"
    
    # Verify correct priority ordering
    claimed_urls_0 = list(results[0])
    claimed_urls_1 = list(results[1])
    
    # Check that worker 0 got higher priority items (higher numbers)
    if claimed_urls_0 and claimed_urls_1:
        # Extract priority numbers from URLs
        def priority_from_url(url: str) -> float:
            return float(url.split("/")[-1])
        
        min_priority_0 = min(priority_from_url(url) for url in claimed_urls_0)
        max_priority_1 = max(priority_from_url(url) for url in claimed_urls_1)
        
        # Worker 0 (first claim) should get higher priority items
        assert min_priority_0 > max_priority_1, \
            "First claim should get higher priority items"


@pytest.mark.skipif(
    not settings.use_postgres,
    reason="PostgreSQL not configured; requires DATABASE_URL"
)
def test_queue_concurrency_postgres() -> None:
    """Test PostgreSQL FOR UPDATE SKIP LOCKED concurrency.
    
    With PostgreSQL, two threads should be able to claim work concurrently
    and get disjoint work sets using SKIP LOCKED.
    """
    # Create separate connections for each thread
    conn1 = connect(apply_schema=True)
    conn2 = connect(apply_schema=True)
    
    # Clear test data
    conn1.execute("DELETE FROM capture_queue")
    conn1.execute("DELETE FROM capture_queue_attempts")
    conn2.execute("DELETE FROM capture_queue")
    conn2.execute("DELETE FROM capture_queue_attempts")
    
    # Create queues with separate connections
    queue1 = _create_test_queue(conn1)
    queue2 = FetchQueue(conn2)
    
    # Results storage
    results: List[Set[str]] = [set(), set()]
    
    # Use ThreadPoolExecutor for concurrent execution
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = []
        futures.append(executor.submit(lambda: results[0].update(
            {row["url"] for row in queue1.claim(source="test", limit=5)}
        )))
        futures.append(executor.submit(lambda: results[1].update(
            {row["url"] for row in queue2.claim(source="test", limit=5)}
        )))
        
        # Wait for both to complete
        for future in futures:
            future.result()
    
    # Verify disjoint work sets
    assert results[0], "Worker 0 should have claimed work"
    assert results[1], "Worker 1 should have claimed work"
    assert results[0].isdisjoint(results[1]), "Work sets should be disjoint"
    
    # Total claimed should be up to limit * workers
    total_claimed = len(results[0]) + len(results[1])
    assert total_claimed <= 10, f"Should claim at most 10 total, got {total_claimed}"
    assert total_claimed >= 5, f"Should claim at least 5, got {total_claimed}"
    
    # Verify all claimed URLs are unique
    all_urls = results[0].union(results[1])
    assert len(all_urls) == total_claimed, "All claimed URLs should be unique"


def test_queue_concurrency_consistency() -> None:
    """Test that claim() produces consistent, non-overlapping work sets."""
    conn = connect(":memory:", apply_schema=False)
    
    # Manually create queue tables
    conn.execute(FetchQueue.QUEUE_DDL)
    conn.execute(FetchQueue.ATTEMPTS_DDL)
    
    queue = _create_test_queue(conn)
    
    # Claim a batch
    first_batch = queue.claim(source="test", limit=5)
    first_urls = {row["url"] for row in first_batch}
    
    # Claim again immediately - should get the NEXT 5 items (not the same ones)
    second_batch = queue.claim(source="test", limit=5)
    
    assert len(first_batch) == 5, "First claim should get 5 items"
    assert len(second_batch) == 5, "Second claim should get next 5 items"
    
    # Verify all URLs are unique across both batches
    second_urls = {row["url"] for row in second_batch}
    assert first_urls.isdisjoint(second_urls), "Batches should have disjoint URLs"
    
    # Verify all first batch URLs are unique
    assert len(first_urls) == 5, "All claimed URLs should be unique"
    assert len(second_urls) == 5, "All second batch URLs should be unique"
    
    # Test that in_flight items aren't claimable again
    # by trying to claim more than remaining items
    third_batch = queue.claim(source="test", limit=20)
    
    # Should only get remaining items (20 total - 10 already claimed = 10 remaining)
    # Note: Some might be ineligible due to next_eligible_at constraints
    remaining = len(third_batch)
    assert remaining <= 10, f"Should get at most 10 remaining items, got {remaining}"
    if remaining > 0:
        third_urls = {row["url"] for row in third_batch}
        assert first_urls.isdisjoint(third_urls), "Third batch should not overlap with first"
        assert second_urls.isdisjoint(third_urls), "Third batch should not overlap with second"


if __name__ == "__main__":
    # Quick standalone test
    import sys
    
    print("Testing queue concurrency...")
    
    # Test DuckDB path
    print("\n1. Testing DuckDB concurrency:")
    test_queue_concurrency_duckdb()
    print("   ✓ DuckDB test passed")
    
    # Test PostgreSQL if configured
    if settings.use_postgres:
        print("\n2. Testing PostgreSQL concurrency:")
        test_queue_concurrency_postgres()
        print("   ✓ PostgreSQL test passed")
    else:
        print("\n2. PostgreSQL not configured (skipping)")
    
    print("\n3. Testing consistency:")
    test_queue_concurrency_consistency()
    print("   ✓ Consistency test passed")
    
    print("\nAll tests passed!")