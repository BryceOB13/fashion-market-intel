"""Per-domain rate limiting and bounded retries.

Implements Collection Standard steps 12 and 13:

- Step 12 (Rate and concurrency): default to one page at a time per
  domain with a conservative fixed delay; honor published limits and
  Retry-After. A 403 or challenge is a stop condition for that route;
  this module never retries it or changes identity on the same route.
- Step 13 (Retries): retry only transient network and 5xx failures,
  with a small bounded count and backoff. Do not hammer 429s; defer
  according to Retry-After. Do not retry challenge pages as content.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

__all__ = ["DomainRateLimiter", "StopRoute", "domain_of"]


class StopRoute(RuntimeError):
    """Stop condition for a route (step 12).

    Raised on a 403 or challenge response. The caller records a blocked
    run; nothing that uses this limiter retries the response. The Grailed
    flow's two routes are described in docs/CAPTURE_STANDARD.md.
    """


def domain_of(url: str) -> str:
    """Lowercased host of a URL, used as the serialization key (step 12)."""
    host = (urlsplit(url).hostname or "").lower()
    return host or url.lower()


def _status_of(response: Any) -> int | None:
    """HTTP status from an httpx-style or generic response object."""
    for attr in ("status_code", "status"):
        value = getattr(response, attr, None)
        if isinstance(value, int):
            return value
    return None


def _retry_after_seconds(response: Any, default: float) -> float:
    """Parse Retry-After as delta seconds or an HTTP date (step 13)."""
    headers = getattr(response, "headers", None) or {}
    raw = None
    for key in ("Retry-After", "retry-after"):
        try:
            raw = headers.get(key)
        except AttributeError:
            raw = None
        if raw:
            break
    if not raw:
        return default
    raw = str(raw).strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return default


def _transient_exception_types() -> tuple[type[BaseException], ...]:
    """Exception types treated as transient network failures (step 13)."""
    types: list[type[BaseException]] = [ConnectionError, TimeoutError]
    try:
        import httpx

        types.append(httpx.TransportError)
    except ImportError:  # pragma: no cover
        pass
    return tuple(types)


class DomainRateLimiter:
    """One page at a time per domain with conservative pacing (step 12).

    Each domain has its own lock, so requests to the same domain are
    strictly serialized while different domains proceed independently.
    A fixed delay is enforced between consecutive requests to the same
    domain. fetch() adds the step 13 retry discipline: Retry-After is
    honored on 429, transient network and 5xx failures are retried a
    small bounded number of times with backoff, other 4xx responses are
    returned without retry, and 403 raises StopRoute.

    sleep and clock are injectable for tests.
    """

    def __init__(
        self,
        delay_seconds: float = 5.0,
        max_retries: int = 2,
        backoff_seconds: float = 1.0,
        backoff_multiplier: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.delay_seconds = float(delay_seconds)
        self.max_retries = int(max_retries)
        self.backoff_seconds = float(backoff_seconds)
        self.backoff_multiplier = float(backoff_multiplier)
        self._sleep = sleep
        self._clock = clock
        self._registry_lock = threading.Lock()
        self._domain_locks: dict[str, threading.Lock] = {}
        self._last_request_at: dict[str, float] = {}

    def _lock_for(self, domain: str) -> threading.Lock:
        with self._registry_lock:
            lock = self._domain_locks.get(domain)
            if lock is None:
                lock = threading.Lock()
                self._domain_locks[domain] = lock
            return lock

    @contextmanager
    def acquire(self, domain: str) -> Iterator[None]:
        """Hold the domain's slot, pacing by the fixed delay (step 12).

        Exactly one caller per domain may hold the slot; the conservative
        delay is applied between consecutive holds on the same domain.
        """
        lock = self._lock_for(domain)
        with lock:
            last = self._last_request_at.get(domain)
            if last is not None:
                remaining = self.delay_seconds - (self._clock() - last)
                if remaining > 0:
                    self._sleep(remaining)
            try:
                yield
            finally:
                self._last_request_at[domain] = self._clock()

    def fetch(
        self,
        url: str,
        send: Callable[[str], Any],
        domain: str | None = None,
    ) -> Any:
        """Send one request under the rate policy (steps 12 and 13).

        send(url) performs the actual request and returns a response
        object exposing an integer status (status_code or status) and
        optionally headers. Behavior by outcome:

        - 2xx/3xx: returned immediately.
        - 403: raises StopRoute; the route stops, identity is never
          rotated (step 12).
        - 429: defers according to Retry-After, then retries within the
          bounded retry budget (step 13).
        - 5xx and transient network exceptions: retried up to
          max_retries with multiplicative backoff; the final response is
          returned (or the final exception re-raised) once the budget is
          exhausted.
        - any other 4xx: returned without retry; the caller records a
          failed observation.
        """
        key = domain or domain_of(url)
        transient = _transient_exception_types()
        with self.acquire(key):
            retries_used = 0
            backoff = self.backoff_seconds
            while True:
                try:
                    response = send(url)
                except transient:
                    if retries_used >= self.max_retries:
                        raise
                    retries_used += 1
                    self._sleep(backoff)
                    backoff *= self.backoff_multiplier
                    continue

                status = _status_of(response)
                if status is None:
                    return response
                if status == 403:
                    raise StopRoute(
                        f"403 for {url!r}: stop condition for this route (Collection "
                        "Standard step 12); this client does not retry it."
                    )
                if status == 429:
                    if retries_used >= self.max_retries:
                        return response
                    retries_used += 1
                    self._sleep(_retry_after_seconds(response, self.delay_seconds))
                    continue
                if 500 <= status <= 599:
                    if retries_used >= self.max_retries:
                        return response
                    retries_used += 1
                    self._sleep(backoff)
                    backoff *= self.backoff_multiplier
                    continue
                # 2xx, 3xx and non-retryable 4xx.
                return response
