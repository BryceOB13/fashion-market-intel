"""DuckDB-backed fetch queue: what to capture next, and when.

This is the planner half of the capture path. It decides WHAT to fetch
and in WHICH ORDER; something else (a human's own browser session, an
official API client, or a local import) produces the bytes. The queue
never fetches anything itself, which is why it can be the one component
that records a blocked page as what it is: a blocked route
becomes a recorded state transition, not a retry loop.

Collection Standard controls this module implements:

- Step 12 (Rate and concurrency): a 403 or challenge is a stop condition
  for that route. fail(blocked=True) moves the row to 'blocked', and the
  per-source circuit breaker stops handing out work for a source that
  keeps returning blocked pages. Nothing here fetches, so nothing here
  retries.
- Step 13 (Retries): failures are deferred, not repeated. Every failure
  pushes next_eligible_at out on an exponential curve with a documented
  base and cap.
- Step 15 (Consistency sample) and conditional refetch: a page that
  keeps returning the same content hash backs off geometrically, via
  fmi.capture.freshness. Recapture budget goes to pages that change.
- Step 17 (Change control): last_content_sha256 is kept per URL so an
  unchanged capture is recognizable without re-parsing.

Why the DDL lives here
----------------------
fmi.db.ddl is generated from spec/unified_schema.json: it is a pure
projection of the workbook's 16 canonical tables, and editing it by hand
would break that property (and the fidelity check). capture_queue,
capture_queue_attempts and their sequence are operational scaffolding,
not workbook entities: they hold no analytical facts, and dropping them
loses only scheduling state, never observations. So their CREATE TABLE
IF NOT EXISTS statements live in this class and are applied on
construction.

Concurrency note
----------------
DuckDB is a single-writer store. claim() is atomic because it is a
single UPDATE ... RETURNING statement, so two sequential claims can
never hand out the same row: the first one flips state to 'in_flight'
inside the same statement that returns it. There is no SKIP LOCKED here
and none is needed; a crashed run is recovered by
release_stale_in_flight rather than by lock expiry.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fmi.capture import freshness

__all__ = [
    "CLAIMABLE_STATES",
    "DEFAULT_BACKOFF_BASE_MINUTES",
    "DEFAULT_BACKOFF_CAP_MINUTES",
    "DEFAULT_BLOCKED_BASE_MINUTES",
    "DEFAULT_CIRCUIT_COOLDOWN_MINUTES",
    "DEFAULT_CIRCUIT_THRESHOLD",
    "FETCH_OUTCOMES",
    "OUTCOMES",
    "STATES",
    "TRACKING_PARAM_PREFIXES",
    "TRACKING_PARAMS",
    "FetchQueue",
    "QueueError",
    "normalize_url",
]

logger = logging.getLogger(__name__)

STATES: tuple[str, ...] = (
    "pending",
    "in_flight",
    "done",
    "failed",
    "blocked",
    "skipped",
)

# claim() only hands out work that is pending or has failed transiently.
# 'blocked' is deliberately absent: a blocked row is a stop condition
# for that route (step 12), and returning it to the queue is a human
# decision made through unblock(), never an automatic retry.
CLAIMABLE_STATES: tuple[str, ...] = ("pending", "failed")

OUTCOMES: tuple[str, ...] = ("ok", "unchanged", "failed", "blocked", "skipped")

# The outcomes that record what happened when a page was actually
# fetched. 'skipped' is deliberately absent: it is a policy retirement
# (robots disallows the path, the scope gate has no basis for it) decided
# without contacting the host, so it says nothing about whether the host
# is still returning blocked pages and must not close the circuit breaker.
FETCH_OUTCOMES: tuple[str, ...] = ("ok", "unchanged", "failed", "blocked")

# Query parameters dropped when computing a URL's normalized identity:
# campaign and referral tags name how a human arrived at a page, not
# which page it is. Two spellings of one listing must be one queue row,
# or the operator is told to open the same page twice.
TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "fbclid",
        "gclid",
        "g_aggregator",
        "igshid",
        "mc_cid",
        "mc_eid",
        "msclkid",
        "ref",
        "referrer",
        "twclid",
        "yclid",
    }
)

# Whole families of tracking parameters, matched by prefix.
TRACKING_PARAM_PREFIXES: tuple[str, ...] = ("utm_",)

# Exponential backoff for transient failures: 30 minutes, doubling, and
# clamped at 24 hours. attempt 1 -> 30m, 2 -> 1h, 3 -> 2h, ... 7 -> 24h.
DEFAULT_BACKOFF_BASE_MINUTES = 30.0
DEFAULT_BACKOFF_CAP_MINUTES = 1440.0

# A blocked page is not a transient failure, so it starts much further
# out on the same curve: 6h, 12h, then the same 24h cap.
DEFAULT_BLOCKED_BASE_MINUTES = 360.0

# The circuit opens when this many consecutive attempts for one source
# were blocked, and stays open for the cooldown before one probe is
# allowed through.
DEFAULT_CIRCUIT_THRESHOLD = 5
DEFAULT_CIRCUIT_COOLDOWN_MINUTES = 180.0

_NOTES_MAX_CHARS = 2000


class QueueError(ValueError):
    """Raised on an invalid queue operation or unknown queue row."""


def normalize_url(url: str) -> str:
    """The identity key of a URL: same page, same key.

    Two spellings an operator can legitimately produce for one listing
    (the address bar copy carrying a grid aggregator tag, the canonical
    link, a trailing slash, an uppercase host) must resolve to one queue
    row. Otherwise the same page is handed out repeatedly and the second
    ingest is refused as "unchanged", which hides the duplication instead
    of reporting it.

    The rule, in order: strip surrounding whitespace, lowercase the
    scheme and host, drop a trailing dot on the host, drop the default
    port for the scheme, drop the fragment, drop tracking parameters and
    sort the rest, and drop a single trailing slash from a non-empty
    path. The raw URL is still stored alongside for provenance; this is
    only the key.

    A string that is not a parseable http(s) URL is returned lowercased
    and stripped, so a local:// or file path key is still stable.
    """
    text = str(url or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return text.lower()
    scheme = parts.scheme.lower()
    host = parts.hostname.lower().rstrip(".")
    default_port = 80 if scheme == "http" else 443
    netloc = host if parts.port in (None, default_port) else f"{host}:{parts.port}"
    kept = [
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if name.lower() not in TRACKING_PARAMS
        and not name.lower().startswith(TRACKING_PARAM_PREFIXES)
    ]
    query = urlencode(sorted(kept))
    path = parts.path
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return urlunsplit((scheme, netloc, path, query, ""))


def _as_utc(value: Any) -> Any:
    """Coerce a DuckDB timestamp to timezone-aware UTC, pass others through."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return value


def _require_aware(value: datetime, name: str) -> datetime:
    """Reject naive datetimes; every queue timestamp is UTC-aware."""
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise QueueError(f"{name} must be timezone aware (UTC), got {value!r}")
    return value.astimezone(timezone.utc)


class FetchQueue:
    """Priority work queue over the operational capture_queue table.

    One row per page, unique on normalize_url(url), so re-planning the
    same frontier is idempotent even when the same listing arrives spelled
    two different ways. A row moves pending -> in_flight -> done | failed
    | blocked | skipped, and next_eligible_at carries the whole scheduling
    decision: freshness policy on success, exponential backoff on
    failure.
    """

    QUEUE_DDL = """
    CREATE TABLE IF NOT EXISTS capture_queue (
        queue_id UUID PRIMARY KEY,
        source VARCHAR NOT NULL,
        url VARCHAR NOT NULL UNIQUE,
        url_kind VARCHAR NOT NULL,
        entity_hint VARCHAR,
        priority DOUBLE NOT NULL,
        state VARCHAR NOT NULL,
        attempts INTEGER NOT NULL,
        last_attempt_at TIMESTAMPTZ,
        last_success_at TIMESTAMPTZ,
        next_eligible_at TIMESTAMPTZ,
        last_content_sha256 VARCHAR,
        last_status VARCHAR,
        notes VARCHAR,
        created_at TIMESTAMPTZ NOT NULL,
        unchanged_streak INTEGER NOT NULL,
        normalized_url VARCHAR
    );
    """
    # normalized_url is the identity key (see normalize_url). url keeps the
    # raw spelling the planner or operator supplied, for provenance.
    #
    # unchanged_streak is the one column beyond the agreed list. The
    # adaptive refetch curve in fmi.capture.freshness needs to know how
    # many consecutive captures came back with the same content hash;
    # a single hash column cannot express a run length, and deriving it
    # from the attempt log on every complete() would be a scan per row.

    ATTEMPTS_DDL = """
    CREATE SEQUENCE IF NOT EXISTS capture_queue_attempt_seq;
    CREATE TABLE IF NOT EXISTS capture_queue_attempts (
        seq BIGINT PRIMARY KEY,
        queue_id UUID,
        source VARCHAR NOT NULL,
        outcome VARCHAR NOT NULL,
        reason VARCHAR,
        recorded_at TIMESTAMPTZ NOT NULL
    );
    """
    # The attempt log is what the circuit breaker reads. A monotonic
    # sequence, not the timestamp, defines "the last N attempts", so the
    # breaker is deterministic even when several outcomes share a
    # timestamp.

    COLUMNS: tuple[str, ...] = (
        "queue_id",
        "source",
        "url",
        "url_kind",
        "entity_hint",
        "priority",
        "state",
        "attempts",
        "last_attempt_at",
        "last_success_at",
        "next_eligible_at",
        "last_content_sha256",
        "last_status",
        "notes",
        "created_at",
        "unchanged_streak",
        "normalized_url",
    )

    def __init__(
        self,
        conn: Any,
        backoff_base_minutes: float = DEFAULT_BACKOFF_BASE_MINUTES,
        backoff_cap_minutes: float = DEFAULT_BACKOFF_CAP_MINUTES,
        blocked_base_minutes: float = DEFAULT_BLOCKED_BASE_MINUTES,
        circuit_threshold: int = DEFAULT_CIRCUIT_THRESHOLD,
        circuit_cooldown_minutes: float = DEFAULT_CIRCUIT_COOLDOWN_MINUTES,
        base_hours: Mapping[str, float] | None = None,
        max_hours: Mapping[str, float] | None = None,
    ) -> None:
        self.conn = conn
        self.backoff_base_minutes = float(backoff_base_minutes)
        self.backoff_cap_minutes = float(backoff_cap_minutes)
        self.blocked_base_minutes = float(blocked_base_minutes)
        self.circuit_threshold = int(circuit_threshold)
        self.circuit_cooldown = timedelta(minutes=float(circuit_cooldown_minutes))
        self.base_hours = dict(base_hours or {})
        self.max_hours = dict(max_hours or {})
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        """Create the operational tables idempotently (see module docstring).

        A capture_queue written before normalized_url existed is migrated
        in place: the column is added, backfilled from the raw url, and a
        unique index is created on it. The backfill can legitimately find
        two old rows that normalize to one key; those are left as they are
        (the index creation is then skipped and logged) rather than being
        merged, because merging would silently discard one row's history.
        """
        self.conn.execute(self.QUEUE_DDL)
        self.conn.execute(self.ATTEMPTS_DDL)
        self.conn.execute("ALTER TABLE capture_queue ADD COLUMN IF NOT EXISTS normalized_url VARCHAR")
        missing = self.conn.execute(
            "SELECT queue_id, url FROM capture_queue WHERE normalized_url IS NULL"
        ).fetchall()
        for queue_id, url in missing:
            self.conn.execute(
                "UPDATE capture_queue SET normalized_url = ? WHERE queue_id = ?",
                [normalize_url(str(url)), str(queue_id)],
            )
        try:
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS capture_queue_normalized_url_idx "
                "ON capture_queue (normalized_url)"
            )
        except Exception as exc:  # pre-existing duplicates from an older schema
            logger.warning(
                "capture_queue holds rows that normalize to the same URL, so the "
                "unique index was not created (%s). enqueue() still dedupes on the "
                "normalized key; merge or retire the duplicates to restore the "
                "hard constraint.",
                exc,
            )

    # ---- helpers ---------------------------------------------------

    @staticmethod
    def _now(now: datetime | None) -> datetime:
        return _require_aware(now, "now") if now is not None else datetime.now(timezone.utc)

    def _row(self, values: Sequence[Any]) -> dict[str, Any]:
        """Turn a SELECT of COLUMNS into a dict with UTC datetimes."""
        row = {name: _as_utc(value) for name, value in zip(self.COLUMNS, values)}
        row["queue_id"] = str(row["queue_id"])
        return row

    def _select_sql(self) -> str:
        return f"SELECT {', '.join(self.COLUMNS)} FROM capture_queue"

    def get(self, queue_id: str) -> dict[str, Any] | None:
        """One queue row by id, or None."""
        values = self.conn.execute(
            f"{self._select_sql()} WHERE queue_id = ?", [str(queue_id)]
        ).fetchone()
        return self._row(values) if values is not None else None

    def get_by_url(self, url: str) -> dict[str, Any] | None:
        """One queue row by url, or None.

        Resolution is on the normalized key, so the row can be found from
        any spelling of the same page: the URL the planner queued, the
        canonical link the saved page reports, or the address-bar copy
        carrying a tracking parameter. An exact match on the raw url is
        tried first so a row stored before the migration still resolves.
        """
        values = self.conn.execute(f"{self._select_sql()} WHERE url = ?", [str(url)]).fetchone()
        if values is None:
            values = self.conn.execute(
                f"{self._select_sql()} WHERE normalized_url = ? ORDER BY created_at LIMIT 1",
                [normalize_url(url)],
            ).fetchone()
        return self._row(values) if values is not None else None

    def _require(self, queue_id: str) -> dict[str, Any]:
        row = self.get(queue_id)
        if row is None:
            raise QueueError(f"no capture_queue row with queue_id {queue_id!r}")
        return row

    @staticmethod
    def _append_note(existing: str | None, text: str, now: datetime) -> str:
        """Append a timestamped line to notes, keeping the field bounded."""
        stamped = f"{now.isoformat()} {text}"
        merged = f"{existing}\n{stamped}" if existing else stamped
        if len(merged) > _NOTES_MAX_CHARS:
            merged = merged[-_NOTES_MAX_CHARS:]
        return merged

    def _refresh_base(self, url_kind: str) -> tuple[float | None, float | None]:
        return self.base_hours.get(url_kind), self.max_hours.get(url_kind)

    # ---- enqueue ---------------------------------------------------

    def enqueue(
        self,
        source: str,
        url: str,
        url_kind: str,
        entity_hint: str | None = None,
        priority: float = 0.0,
        now: datetime | None = None,
    ) -> str:
        """Add one URL, or raise the priority of the page already queued.

        Idempotent on normalize_url(url), not on the raw string: the same
        listing spelled with a tracking parameter, a trailing slash, an
        uppercase host or a different scheme is one page and gets one row.
        Re-planning the same frontier therefore never duplicates work and
        never resets a row's history. An existing row keeps its state,
        attempts, hashes, schedule and original url; only priority moves,
        and only upward, so a URL that a later signal made more important
        is promoted while one already in flight is not disturbed.

        Returns the queue_id of the new or existing row.
        """
        source = str(source or "").strip()
        if not source:
            raise QueueError("source is required on a queue row")
        url = str(url or "").strip()
        if not url:
            raise QueueError("url is required on a queue row")
        kind = str(url_kind or "").strip().lower()
        if kind not in freshness.URL_KINDS:
            raise QueueError(
                f"url_kind {url_kind!r} must be one of {freshness.URL_KINDS}"
            )
        moment = self._now(now)
        new_priority = float(priority)
        key = normalize_url(url)

        existing = self.conn.execute(
            "SELECT queue_id FROM capture_queue WHERE normalized_url = ? "
            "ORDER BY created_at LIMIT 1",
            [key],
        ).fetchone()
        if existing is None:
            self.conn.execute(
                """
                INSERT INTO capture_queue (
                    queue_id, source, url, url_kind, entity_hint, priority, state,
                    attempts, last_attempt_at, last_success_at, next_eligible_at,
                    last_content_sha256, last_status, notes, created_at,
                    unchanged_streak, normalized_url
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, NULL, NULL, ?, NULL, NULL,
                          NULL, ?, 0, ?)
                ON CONFLICT (url) DO NOTHING
                """,
                [
                    str(uuid.uuid4()),
                    source,
                    url,
                    kind,
                    entity_hint,
                    new_priority,
                    moment,
                    moment,
                    key,
                ],
            )
        # Separate statement so the upward-only rule is explicit and the
        # existing row's other columns are provably untouched.
        self.conn.execute(
            "UPDATE capture_queue SET priority = ? WHERE normalized_url = ? AND priority < ?",
            [new_priority, key, new_priority],
        )
        row = self.get_by_url(url)
        if row is None:  # pragma: no cover - insert or conflict always leaves a row
            raise QueueError(f"enqueue failed to persist {url!r}")
        return str(row["queue_id"])

    def enqueue_many(
        self,
        rows: Iterable[Mapping[str, Any]],
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Enqueue many rows, reporting what happened to each.

        Each mapping needs source, url and url_kind, and may carry
        entity_hint and priority. Returns counts of inserted rows,
        rows whose priority was raised, and rows left unchanged, so a
        planning pass can log its effect instead of guessing.
        """
        moment = self._now(now)
        counts = {"inserted": 0, "priority_raised": 0, "unchanged": 0}
        for row in rows:
            url = str(row.get("url") or "").strip()
            before = self.get_by_url(url) if url else None
            priority = float(row.get("priority") or 0.0)
            self.enqueue(
                source=row.get("source", ""),
                url=row.get("url", ""),
                url_kind=row.get("url_kind", ""),
                entity_hint=row.get("entity_hint"),
                priority=priority,
                now=moment,
            )
            if before is None:
                counts["inserted"] += 1
            elif float(before["priority"]) < priority:
                counts["priority_raised"] += 1
            else:
                counts["unchanged"] += 1
        return counts

    # ---- claim -----------------------------------------------------

    def claim(
        self,
        source: str | None = None,
        limit: int = 10,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Hand out the highest-priority eligible rows, marking them in_flight.

        Eligible means state is pending or failed AND next_eligible_at is
        at or before now. Rows come back ordered by priority descending,
        then by how long they have been eligible.

        The whole selection is one UPDATE ... RETURNING statement, so it
        is atomic: a row handed to one caller is already 'in_flight' by
        the time it is returned and a second claim cannot see it.

        Sources whose circuit breaker is open are skipped, and the reason
        is logged. Asking for a specific blocked source returns an empty
        list rather than pretending there is no work.

        A source whose breaker has just closed on the cooldown is in the
        probe state (see probe_only): this hands out exactly ONE row for
        it, never a batch, because the last thing that source did was
        refuse us circuit_threshold times running. In a multi-source claim
        such a source is left out of the batch entirely and named in the
        log, so its one probe is a deliberate per-source claim rather than
        a row buried in a wider run.
        """
        if limit <= 0:
            return []
        moment = self._now(now)

        params: list[Any] = []
        conditions = [
            f"state IN ({', '.join('?' for _ in CLAIMABLE_STATES)})",
            "next_eligible_at <= ?",
        ]
        params.extend(CLAIMABLE_STATES)
        params.append(moment)

        if source is not None:
            if self.circuit_open(source, now=moment):
                logger.warning(
                    "claim suppressed for source %r: circuit breaker open after %d "
                    "consecutive blocked attempts (Collection Standard step 12: a "
                    "block is a stop condition, not a retry cue)",
                    source,
                    self.consecutive_blocks(source),
                )
                return []
            conditions.append("source = ?")
            params.append(str(source))
            if self.probe_only(source, now=moment):
                logger.warning(
                    "claim for source %r is capped at one probe: the breaker closed "
                    "on its cooldown but the last %d fetch outcomes were blocked "
                    "(Collection Standard step 12)",
                    source,
                    self.consecutive_blocks(source),
                )
                limit = 1
        else:
            suppressed = set(self.open_circuits(now=moment))
            probes = {s for s in self.known_sources() if self.probe_only(s, now=moment)}
            if probes:
                logger.warning(
                    "claim excluding source(s) allowed only one probe: %s; claim each "
                    "explicitly with claim(source=...) to send it",
                    ", ".join(sorted(probes)),
                )
            suppressed |= probes
            if suppressed:
                logger.warning(
                    "claim skipping source(s) with an open or probing circuit breaker: %s",
                    ", ".join(sorted(suppressed)),
                )
                placeholders = ", ".join("?" for _ in suppressed)
                conditions.append(f"source NOT IN ({placeholders})")
                params.extend(sorted(suppressed))

        select_params = list(params)
        select_params.append(int(limit))

        # Determine database dialect
        from fmi.config import settings
        if settings.use_postgres:
            # PostgreSQL with FOR UPDATE SKIP LOCKED
            sql = f"""
            WITH candidates AS (
                SELECT queue_id
                FROM capture_queue
                WHERE {' AND '.join(conditions)}
                ORDER BY priority DESC, next_eligible_at ASC, url ASC
                LIMIT ?
                FOR UPDATE SKIP LOCKED
            )
            UPDATE capture_queue
            SET state = 'in_flight',
                last_attempt_at = ?
            FROM candidates
            WHERE capture_queue.queue_id = candidates.queue_id
            RETURNING {', '.join('capture_queue.' + col for col in self.COLUMNS)}
            """
        else:
            # DuckDB (original implementation)
            sql = f"""
            UPDATE capture_queue
               SET state = 'in_flight',
                   last_attempt_at = ?
             WHERE queue_id IN (
                    SELECT queue_id
                      FROM capture_queue
                     WHERE {' AND '.join(conditions)}
                     ORDER BY priority DESC, next_eligible_at ASC, url ASC
                     LIMIT ?
                   )
            RETURNING {', '.join(self.COLUMNS)}
            """

        values = self.conn.execute(sql, [moment, *select_params]).fetchall()
        claimed = [self._row(v) for v in values]
        # RETURNING order is unspecified; restore the planner's order.
        claimed.sort(
            key=lambda row: (
                -float(row["priority"]),
                row["next_eligible_at"] or row["created_at"],
                row["url"],
            )
        )
        return claimed

    # ---- outcomes --------------------------------------------------

    def complete(
        self,
        queue_id: str,
        content_sha256: str | None = None,
        unchanged: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Mark a capture successful and schedule the next visit.

        unchanged, or a content_sha256 equal to the stored one, extends
        the unchanged streak and pushes the next visit out geometrically
        through fmi.capture.freshness.next_refresh_at. Content that
        changed resets the streak, so the URL returns to the floor of the
        refresh curve. Either way the row lands in 'done' with
        last_success_at set; it becomes claimable again only when a later
        planning pass re-enqueues it, or when requeue_due() promotes it.
        """
        row = self._require(queue_id)
        moment = self._now(now)
        same_hash = (
            content_sha256 is not None
            and row["last_content_sha256"] is not None
            and content_sha256 == row["last_content_sha256"]
        )
        is_unchanged = bool(unchanged or same_hash)
        streak = int(row["unchanged_streak"] or 0) + 1 if is_unchanged else 0
        base, ceiling = self._refresh_base(row["url_kind"])
        next_at = freshness.next_refresh_at(
            row["url_kind"],
            last_success_at=moment,
            unchanged_streak=streak,
            base_hours=base,
            max_hours=ceiling,
        )
        status = "unchanged" if is_unchanged else "ok"
        self.conn.execute(
            """
            UPDATE capture_queue
               SET state = 'done',
                   last_success_at = ?,
                   last_attempt_at = ?,
                   next_eligible_at = ?,
                   last_content_sha256 = COALESCE(?, last_content_sha256),
                   last_status = ?,
                   unchanged_streak = ?
             WHERE queue_id = ?
            """,
            [moment, moment, next_at, content_sha256, status, streak, str(queue_id)],
        )
        self.record_outcome(row["source"], status, queue_id=queue_id, now=moment)
        return self._require(queue_id)

    def fail(
        self,
        queue_id: str,
        reason: str,
        blocked: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record a failed attempt and defer the row.

        attempts increments and next_eligible_at moves out on the
        exponential curve documented in backoff_minutes: 30 minutes
        doubling to a 24 hour cap for transient failures, starting at 6
        hours for a blocked route.

        blocked=True means the page was not content: a 403, a challenge
        page, or a robots read that came back unknown. The row goes to
        'blocked' and claim() will not hand it out again; only unblock()
        can, and that is a human decision. Nothing in this path retries a
        challenge page as if it were content.
        """
        row = self._require(queue_id)
        moment = self._now(now)
        attempts = int(row["attempts"] or 0) + 1
        delay = self.backoff_minutes(attempts, blocked=blocked)
        next_at = moment + timedelta(minutes=delay)
        state = "blocked" if blocked else "failed"
        note = self._append_note(
            row["notes"],
            f"{state}: {reason} (attempt {attempts}, deferred {delay:g} min)",
            moment,
        )
        self.conn.execute(
            """
            UPDATE capture_queue
               SET state = ?,
                   attempts = ?,
                   last_attempt_at = ?,
                   next_eligible_at = ?,
                   last_status = ?,
                   notes = ?
             WHERE queue_id = ?
            """,
            [state, attempts, moment, next_at, state, note, str(queue_id)],
        )
        self.record_outcome(row["source"], state, queue_id=queue_id, now=moment, reason=reason)
        return self._require(queue_id)

    def skip(
        self,
        queue_id: str,
        reason: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Retire a row without attempting it.

        The state for a policy decision rather than a failure: robots.txt
        disallows the path, the scope gate has no access basis for it, or
        the URL turned out to be out of scope. A skipped row is never
        claimed again, and the reason is kept in notes as the audit trail
        for why it was never fetched.
        """
        row = self._require(queue_id)
        moment = self._now(now)
        note = self._append_note(row["notes"], f"skipped: {reason}", moment)
        self.conn.execute(
            """
            UPDATE capture_queue
               SET state = 'skipped',
                   last_attempt_at = ?,
                   last_status = 'skipped',
                   notes = ?
             WHERE queue_id = ?
            """,
            [moment, note, str(queue_id)],
        )
        self.record_outcome(row["source"], "skipped", queue_id=queue_id, now=moment, reason=reason)
        return self._require(queue_id)

    def unblock(
        self,
        queue_id: str,
        reason: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Return a blocked row to the queue as an explicit human decision.

        A block is a stop condition, so nothing automatic calls this. It
        exists so that when the situation actually changes (the human is
        present to browse the page in their own session, or the site's
        stance changed), the route can be reopened with the reason
        recorded, rather than by editing rows by hand.
        """
        row = self._require(queue_id)
        moment = self._now(now)
        note = self._append_note(row["notes"], f"unblocked by human: {reason}", moment)
        self.conn.execute(
            """
            UPDATE capture_queue
               SET state = 'pending',
                   attempts = 0,
                   next_eligible_at = ?,
                   last_status = 'unblocked',
                   notes = ?
             WHERE queue_id = ?
            """,
            [moment, note, str(queue_id)],
        )
        return self._require(queue_id)

    def backoff_minutes(self, attempts: int, blocked: bool = False) -> float:
        """Exponential backoff delay in minutes for the nth attempt.

        delay = min(base * 2 ** (attempts - 1), cap), with base 30
        minutes for a transient failure and 6 hours for a blocked route,
        both capped at 24 hours. Monotonically non-decreasing in
        attempts and never above the cap, so a permanently broken URL
        settles into one attempt per day instead of growing without
        bound.
        """
        n = max(1, int(attempts))
        base = self.blocked_base_minutes if blocked else self.backoff_base_minutes
        delay = base * float(2 ** min(n - 1, 40))
        return min(delay, self.backoff_cap_minutes)

    # ---- recovery and reporting -----------------------------------

    def release_stale_in_flight(
        self,
        older_than_minutes: float = 60.0,
        now: datetime | None = None,
    ) -> int:
        """Return rows stranded in_flight by a crashed run to 'pending'.

        A run that dies between claim() and complete() leaves its rows
        in_flight forever otherwise. Rows whose last_attempt_at is older
        than the cutoff become immediately eligible again; attempts is
        not incremented, because nothing was learned about the URL. The
        release is recorded in notes so a chronically stranded URL is
        visible rather than silently re-tried.
        """
        moment = self._now(now)
        cutoff = moment - timedelta(minutes=float(older_than_minutes))
        stale = self.conn.execute(
            f"{self._select_sql()} WHERE state = 'in_flight' "
            "AND (last_attempt_at IS NULL OR last_attempt_at <= ?)",
            [cutoff],
        ).fetchall()
        released = 0
        for values in stale:
            row = self._row(values)
            note = self._append_note(
                row["notes"],
                f"released from in_flight after {older_than_minutes:g} min with no outcome",
                moment,
            )
            self.conn.execute(
                """
                UPDATE capture_queue
                   SET state = 'pending',
                       next_eligible_at = ?,
                       last_status = 'released',
                       notes = ?
                 WHERE queue_id = ?
                """,
                [moment, note, row["queue_id"]],
            )
            released += 1
        if released:
            logger.info("released %d stale in_flight queue row(s)", released)
        return released

    def requeue_due(self, now: datetime | None = None) -> int:
        """Move 'done' rows whose refresh time has arrived back to 'pending'.

        complete() already computed next_eligible_at from the freshness
        policy; this is the sweep that acts on it, so a repeatable
        sequence is just requeue_due() then claim().
        """
        moment = self._now(now)
        rows = self.conn.execute(
            "SELECT queue_id FROM capture_queue WHERE state = 'done' AND next_eligible_at <= ?",
            [moment],
        ).fetchall()
        for (queue_id,) in rows:
            self.conn.execute(
                "UPDATE capture_queue SET state = 'pending' WHERE queue_id = ?",
                [str(queue_id)],
            )
        return len(rows)

    def stats(self) -> dict[str, int]:
        """Counts by state, with every known state present (zero filled)."""
        counts = {state: 0 for state in STATES}
        for state, count in self.conn.execute(
            "SELECT state, COUNT(*) FROM capture_queue GROUP BY state"
        ).fetchall():
            counts[str(state)] = int(count)
        counts["total"] = sum(counts[state] for state in STATES)
        return counts

    def candidates(
        self,
        source: str | None = None,
        limit: int = 500,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Eligible rows in planner order, without claiming them.

        This is what feeds fmi.capture.freshness.plan_budget: look at the
        frontier, cut it to the run's budget, and only then claim the
        survivors.
        """
        moment = self._now(now)
        params: list[Any] = [*CLAIMABLE_STATES, moment]
        clause = (
            f"WHERE state IN ({', '.join('?' for _ in CLAIMABLE_STATES)}) "
            "AND next_eligible_at <= ?"
        )
        if source is not None:
            clause += " AND source = ?"
            params.append(str(source))
        values = self.conn.execute(
            f"{self._select_sql()} {clause} "
            "ORDER BY priority DESC, next_eligible_at ASC, url ASC LIMIT ?",
            [*params, int(limit)],
        ).fetchall()
        return [self._row(v) for v in values]

    # ---- circuit breaker -------------------------------------------

    def record_outcome(
        self,
        source: str,
        outcome: str,
        queue_id: str | None = None,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> None:
        """Append one attempt outcome to the log the breaker reads.

        complete(), fail() and skip() call this themselves; call it
        directly only for an attempt that never reached a queue row (a
        robots read that came back unknown, for example, which is a
        blocked outcome for the source even though no row was claimed).
        """
        if outcome not in OUTCOMES:
            raise QueueError(f"outcome {outcome!r} must be one of {OUTCOMES}")
        moment = self._now(now)
        self.conn.execute(
            """
            INSERT INTO capture_queue_attempts (seq, queue_id, source, outcome, reason, recorded_at)
            VALUES (nextval('capture_queue_attempt_seq'), ?, ?, ?, ?, ?)
            """,
            [str(queue_id) if queue_id else None, str(source), outcome, reason, moment],
        )

    def recent_outcomes(self, source: str, limit: int | None = None) -> list[dict[str, Any]]:
        """The most recent attempt outcomes for a source, newest first."""
        n = self.circuit_threshold if limit is None else int(limit)
        rows = self.conn.execute(
            "SELECT outcome, recorded_at, reason FROM capture_queue_attempts "
            "WHERE source = ? ORDER BY seq DESC LIMIT ?",
            [str(source), n],
        ).fetchall()
        return [
            {"outcome": str(o), "recorded_at": _as_utc(at), "reason": reason}
            for o, at, reason in rows
        ]

    def consecutive_blocks(self, source: str) -> int:
        """How many of the most recent fetch attempts for a source were blocked.

        Counts the trailing run of 'blocked' outcomes over FETCH_OUTCOMES
        only; any other fetch outcome ends the run, which is what makes one
        successful capture close the circuit.

        'skipped' rows are excluded from the window entirely. A skip is a
        policy retirement decided without contacting the host (robots
        disallows the path, the scope gate has no basis for it), so it is
        no evidence that a host which just returned five blocked pages has
        stopped doing so. Counting it would let an unrelated robots
        retirement reopen a route mid-cooldown, which is exactly the stop
        condition step 12 forbids reopening automatically.
        """
        placeholders = ", ".join("?" for _ in FETCH_OUTCOMES)
        rows = self.conn.execute(
            f"SELECT outcome FROM capture_queue_attempts WHERE source = ? "
            f"AND outcome IN ({placeholders}) ORDER BY seq DESC LIMIT ?",
            [str(source), *FETCH_OUTCOMES, self.circuit_threshold],
        ).fetchall()
        streak = 0
        for (outcome,) in rows:
            if str(outcome) != "blocked":
                break
            streak += 1
        return streak

    def circuit_open(self, source: str, now: datetime | None = None) -> bool:
        """True when this source must not be fetched right now.

        The breaker opens once circuit_threshold consecutive attempts for
        the source came back blocked. That is the point where continuing
        would be knocking on a door that has been shut five times, which
        step 12 forbids: a block is a stop condition, not a slower retry.

        It closes again either when the cooldown has passed since the
        last block (in which case exactly one probe is allowed through;
        see probe_only) or as soon as any non-blocked fetch outcome is
        recorded for the source.
        """
        if self.circuit_threshold <= 0:
            return False
        if self.consecutive_blocks(source) < self.circuit_threshold:
            return False
        moment = self._now(now)
        last_block = self._last_block_at(source)
        if last_block is None:  # pragma: no cover - threshold implies a block exists
            return False
        return (moment - last_block) < self.circuit_cooldown

    def _last_block_at(self, source: str) -> datetime | None:
        """When this source last returned a blocked page, or None."""
        row = self.conn.execute(
            "SELECT recorded_at FROM capture_queue_attempts WHERE source = ? "
            "AND outcome = 'blocked' ORDER BY seq DESC LIMIT 1",
            [str(source)],
        ).fetchone()
        return _as_utc(row[0]) if row is not None else None

    def probe_only(self, source: str, now: datetime | None = None) -> bool:
        """True when this source may be tried exactly once, not in bulk.

        The state a source is in after the breaker's cooldown has elapsed
        but before anything has actually succeeded: the block streak is
        still at the threshold, so the last thing this host did was refuse
        us five times in a row. Handing out a full batch there would be
        five more knocks on a shut door, which is what step 12 forbids;
        one page is a probe. The state ends as soon as any fetch outcome
        is recorded, because that outcome either resets the streak (the
        host answered) or pushes the cooldown out again (it refused).
        """
        if self.circuit_threshold <= 0:
            return False
        if self.consecutive_blocks(source) < self.circuit_threshold:
            return False
        return not self.circuit_open(source, now=now)

    def prune_attempts(self, keep_per_source: int = 50) -> int:
        """Trim the attempt log to the most recent rows per source.

        The log is scheduling telemetry, not an observation record: the
        breaker only ever reads the last circuit_threshold rows per
        source, and provenance for real captures lives in capture_runs
        and raw_observations. Left alone the log would grow forever, so
        this keeps it bounded. Refuses to trim below the breaker's own
        window, which would blind it.
        """
        keep = int(keep_per_source)
        if keep < self.circuit_threshold:
            raise QueueError(
                f"keep_per_source {keep} is below circuit_threshold "
                f"{self.circuit_threshold}; pruning that far would blind the breaker"
            )
        before = self.conn.execute("SELECT COUNT(*) FROM capture_queue_attempts").fetchone()[0]
        self.conn.execute(
            """
            DELETE FROM capture_queue_attempts
             WHERE seq NOT IN (
                    SELECT seq FROM (
                        SELECT seq,
                               ROW_NUMBER() OVER (
                                   PARTITION BY source ORDER BY seq DESC
                               ) AS rn
                          FROM capture_queue_attempts
                    ) ranked
                     WHERE rn <= ?
                   )
            """,
            [keep],
        )
        after = self.conn.execute("SELECT COUNT(*) FROM capture_queue_attempts").fetchone()[0]
        return int(before) - int(after)

    def known_sources(self) -> list[str]:
        """Every source that has recorded at least one attempt."""
        return [
            str(s)
            for (s,) in self.conn.execute(
                "SELECT DISTINCT source FROM capture_queue_attempts"
            ).fetchall()
        ]

    def open_circuits(self, now: datetime | None = None) -> list[str]:
        """Sources whose breaker is currently open."""
        moment = self._now(now)
        return [s for s in self.known_sources() if self.circuit_open(s, now=moment)]
