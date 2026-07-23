"""Tests for per-domain rate limiting and retries (steps 12 and 13)."""

import threading
import time

import pytest

from fmi.capture.rate_limit import DomainRateLimiter, StopRoute, domain_of


class FakeResponse:
    def __init__(self, status_code, headers=None):
        self.status_code = status_code
        self.headers = headers or {}


def make_limiter(**kwargs):
    kwargs.setdefault("delay_seconds", 0.0)
    kwargs.setdefault("sleep", lambda s: None)
    return DomainRateLimiter(**kwargs)


def test_domain_of():
    assert domain_of("https://WWW.Grailed.com/listings/1") == "www.grailed.com"


def test_same_domain_requests_are_serialized():
    limiter = make_limiter()
    active = {"count": 0, "max": 0}
    guard = threading.Lock()

    def send(url):
        with guard:
            active["count"] += 1
            active["max"] = max(active["max"], active["count"])
        time.sleep(0.02)
        with guard:
            active["count"] -= 1
        return FakeResponse(200)

    threads = [
        threading.Thread(target=limiter.fetch, args=(f"https://grailed.com/l/{i}", send))
        for i in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert active["max"] == 1


def test_different_domains_proceed_concurrently():
    limiter = make_limiter()
    barrier = threading.Barrier(2, timeout=2.0)
    results = []

    def send(url):
        barrier.wait()  # both domains must be in flight at once
        return FakeResponse(200)

    def worker(url):
        results.append(limiter.fetch(url, send).status_code)

    a = threading.Thread(target=worker, args=("https://grailed.com/x",))
    b = threading.Thread(target=worker, args=("https://poshmark.com/y",))
    a.start()
    b.start()
    a.join()
    b.join()
    assert results == [200, 200]


def test_conservative_delay_between_same_domain_requests():
    sleeps = []
    now = {"t": 0.0}

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now["t"] += seconds

    limiter = DomainRateLimiter(delay_seconds=5.0, sleep=fake_sleep, clock=lambda: now["t"])
    send = lambda url: FakeResponse(200)  # noqa: E731
    limiter.fetch("https://grailed.com/a", send)
    limiter.fetch("https://grailed.com/b", send)
    assert sleeps == [5.0]


def test_retry_after_honored_on_429():
    sleeps = []
    responses = [FakeResponse(429, {"Retry-After": "7"}), FakeResponse(200)]
    calls = []

    def send(url):
        calls.append(url)
        return responses.pop(0)

    limiter = make_limiter(sleep=sleeps.append)
    response = limiter.fetch("https://grailed.com/a", send)
    assert response.status_code == 200
    assert len(calls) == 2
    assert 7.0 in sleeps


def test_429_not_hammered_past_retry_budget():
    calls = []

    def send(url):
        calls.append(url)
        return FakeResponse(429, {"Retry-After": "1"})

    limiter = make_limiter(max_retries=2)
    response = limiter.fetch("https://grailed.com/a", send)
    assert response.status_code == 429
    assert len(calls) == 3  # first attempt plus two deferred retries


def test_403_is_stop_condition_not_retry():
    calls = []

    def send(url):
        calls.append(url)
        return FakeResponse(403)

    limiter = make_limiter()
    with pytest.raises(StopRoute):
        limiter.fetch("https://grailed.com/a", send)
    assert len(calls) == 1


def test_5xx_retried_bounded_then_returned():
    calls = []
    sleeps = []

    def send(url):
        calls.append(url)
        return FakeResponse(503)

    limiter = make_limiter(max_retries=2, backoff_seconds=1.0, sleep=sleeps.append)
    response = limiter.fetch("https://grailed.com/a", send)
    assert response.status_code == 503
    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]  # multiplicative backoff


def test_5xx_recovery_returns_success():
    responses = [FakeResponse(500), FakeResponse(200)]
    limiter = make_limiter()
    response = limiter.fetch("https://grailed.com/a", lambda url: responses.pop(0))
    assert response.status_code == 200


def test_plain_4xx_not_retried():
    calls = []

    def send(url):
        calls.append(url)
        return FakeResponse(404)

    limiter = make_limiter()
    response = limiter.fetch("https://grailed.com/a", send)
    assert response.status_code == 404
    assert len(calls) == 1


def test_transient_network_errors_retried_bounded():
    calls = {"n": 0}

    def send(url):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("reset")
        return FakeResponse(200)

    limiter = make_limiter(max_retries=2)
    assert limiter.fetch("https://grailed.com/a", send).status_code == 200
    assert calls["n"] == 3


def test_transient_errors_reraised_after_budget():
    calls = {"n": 0}

    def send(url):
        calls["n"] += 1
        raise TimeoutError("slow")

    limiter = make_limiter(max_retries=2)
    with pytest.raises(TimeoutError):
        limiter.fetch("https://grailed.com/a", send)
    assert calls["n"] == 3
