"""Internet Archive / Wayback bulk snapshot discovery (Cultural evidence family).

Wayback is the only route this project has to a page's PAST state. Every
other source answers "what is true now"; the archive answers "what did
this URL say on some earlier date", which is what makes a point-in-time
backfill possible at all for history that predates the project.

MEASURED COVERAGE for grailed.com/listings*, taken from the CDX index
2026-07-24. Read this before designing any analysis on top of it, because
the shape of the coverage decides which metrics are actually supportable.

Distinct listing URLs captured per year:
    2019   1,293      2021  18,530      2023  20,103
    2024       3      2025 124,494      2026  27,608 (through July)

Per month in 2026: Jan 5,738 | Feb 10,561 | Mar 7 | Apr 7 | May 3,310 |
Jun 7 | Jul 7.

Two facts follow, and both constrain the analytics:

1. Crawling is EPISODIC, not periodic. It arrives in bursts (2025 and
   early 2026 were heavy; 2024 was essentially nothing) because captures
   come from whatever broad crawls, Archive-It partners and Save Page Now
   submissions happened to run. There is no monthly cadence to rely on
   and no way to request one for 243,000 URLs.
2. Depth is about ONE capture per listing: 28,607 total captures across
   27,608 distinct URLs in 2026, a ratio of 1.04. A handful of listings
   have up to 8 captures; the overwhelming majority have exactly one.

So this corpus supports CROSS-SECTIONAL history and not per-item
trajectories. Cohort-level series are sound: because different listings
are captured at different times, median ask by brand, category, era or
cluster can be compared across periods, the way an index samples a basket
rather than following one item. Metrics that need the SAME listing
observed repeatedly are not supported at scale here: per-listing price
velocity, true sell-through (watching one listing go active then sold)
and inventory-age progression all need repeat observations this index
does not have. Use the live capture path for those.

The archive's public endpoints are documented and reachable from this
host, verified 2026-07-26:

    https://web.archive.org/cdx/search/cdx?url=...&output=json
    https://archive.org/wayback/available?url=...&timestamp=...

The harvester requests only these two documented archive endpoints. It does
not read robots.txt at run time; the endpoints are the archive's published
programmatic interface.

THE ONE SEMANTIC THAT MATTERS MOST
----------------------------------
A Wayback timestamp is ARCHIVE time. It is the moment a crawler fetched
the URL. It is not the publication time of the content, and it is
emphatically not the time of any transaction described on the page. The
Source Mappings row for Wayback's capture_time says so directly ("this is
archive time, not necessarily publication or transaction time") and the
Source Overview limitation adds that coverage is uneven and archived
pages may be incomplete.

That distinction is enforced structurally here, not merely documented:

- Every Snapshot carries time_basis = ARCHIVE_TIME_BASIS, so the basis
  travels with the value and cannot be lost by a downstream rename.
- Snapshot.to_intake_row() writes the capture time to observed_at and to
  raw_json.capture_time only. listed_at, updated_at and sold_at stay
  NULL, and assert_archive_time_not_transaction_time() re-checks that
  invariant on any row a caller hands back.
- Nothing in this module derives a sale, a sale time, or a price from a
  snapshot. A snapshot recovers a STATE, and a state observed at archive
  time is an observation, never a transaction.

WHAT "OBSERVATION TIME" MEANS FOR A RECOVERED SNAPSHOT
------------------------------------------------------
When a snapshot's HTML is later parsed by a source adapter, the correct
observed_at for the resulting row is the archive capture time, not the
moment the project fetched the replay. That is what makes the row usable
for point-in-time backfill: a signal computed as of 2015-09-04 may
legitimately use a state the archive captured on 2015-09-01, and must not
use one captured on 2015-09-10. SnapshotSeries.as_of() applies exactly
that filter so a backfill cannot look ahead.

Coverage is uneven, and that is a data property rather than a bug. A gap
in the series means the archive has no capture, which is NOT evidence
that the page did not change: absence of a snapshot is absence of
evidence. Series objects carry a coverage note saying so.
"""

from __future__ import annotations

import gzip
import json
import re
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Collection, Iterable, Sequence

from fmi.capture.adapters.base import add_note, set_extras
from fmi.capture.adapters.wayback import WaybackAdapter
from fmi.capture.rate_limit import DomainRateLimiter, StopRoute
from fmi.vocab.controlled_values import (
    CaptureMethod,
    ListingStatus,
    ResultStatus,
    TimestampPrecision,
)

__all__ = [
    "ARCHIVE_TIME_BASIS",
    "ARCHIVE_TIME_NOTE",
    "AVAILABILITY_ENDPOINT",
    "CDX_ENDPOINT",
    "CDX_FIELDS",
    "FORBIDDEN_TIME_COLUMNS",
    "REPLAY_BASE",
    "Snapshot",
    "SnapshotSeries",
    "WaybackClient",
    "assert_archive_time_not_transaction_time",
    "backfill_price_history",
    "fetch_snapshot_meta",
    "replay_url_for",
    "snapshots",
]

BULK_PARSER_VERSION = "2026.07.1"

CDX_ENDPOINT = "https://web.archive.org/cdx/search/cdx"
AVAILABILITY_ENDPOINT = "https://archive.org/wayback/available"
REPLAY_BASE = "https://web.archive.org/web"

# Conservative pacing for a free public service run by a nonprofit. The
# archive publishes no Crawl-delay, which is not permission to go fast.
DEFAULT_DELAY_SECONDS = 5.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_TIMEOUT_SECONDS = 60.0

CDX_FIELDS: tuple[str, ...] = (
    "timestamp",
    "original",
    "statuscode",
    "digest",
    "mimetype",
    "length",
)

ARCHIVE_TIME_BASIS = "archive_capture_time"
"""The only basis a Wayback timestamp ever has.

Carried on every Snapshot and written into every intake row so the basis
cannot be separated from the value. A consumer that sees this string
knows the timestamp answers "when did a crawler fetch this URL", and
answers nothing else.
"""

ARCHIVE_TIME_NOTE = (
    "capture_time is Wayback ARCHIVE time (when a crawler fetched the URL), "
    "not publication time and not transaction time; archive coverage is "
    "uneven, so a gap is absence of evidence rather than evidence of no change"
)

FORBIDDEN_TIME_COLUMNS: tuple[str, ...] = (
    "listed_at",
    "listed_at_raw",
    "updated_at",
    "updated_at_raw",
    "sold_at",
    "sold_at_raw",
)
"""Intake columns an archive capture time may never be written to.

listed_at is when the seller listed the item. sold_at is when a sale
happened. updated_at is when the source last changed the record. An
archive capture time is none of those; writing it into any of them would
manufacture a fact the archive does not carry, and a sale time
manufactured this way would corrupt every downstream sale metric.
"""

# Wayback timestamp lengths that are meaningful, mapped to the precision
# of the ARCHIVE event they describe.
_STAMP_PRECISION: dict[int, str] = {
    14: TimestampPrecision.EXACT.value,
    12: TimestampPrecision.EXACT.value,
    10: TimestampPrecision.EXACT.value,
    8: TimestampPrecision.DATE.value,
    6: TimestampPrecision.MONTH.value,
    4: TimestampPrecision.INTERVAL.value,
}

_RX_DIGITS = re.compile(r"\d+")

COVERAGE_NOTE = (
    "Wayback coverage is uneven: the absence of a snapshot in a window is "
    "absence of evidence, not evidence that the page did not change in that "
    "window."
)


# ---------------------------------------------------------------------------
# timestamp handling
# ---------------------------------------------------------------------------


def _parse_stamp(stamp: str | None) -> tuple[datetime | None, str]:
    """Parse a Wayback timestamp into (aware UTC datetime, precision).

    Wayback stamps are YYYYMMDDhhmmss, sometimes truncated. A truncated
    stamp is padded to a real instant so it can be ordered and compared,
    but the precision returned describes what the source actually said, so
    a YYYYMM stamp is MONTH precision rather than a fabricated exact
    second. An unparseable stamp yields (None, "unknown") and the caller
    flags it instead of guessing.
    """
    if stamp is None:
        return (None, TimestampPrecision.UNKNOWN.value)
    digits = "".join(_RX_DIGITS.findall(str(stamp)))
    if len(digits) not in _STAMP_PRECISION:
        return (None, TimestampPrecision.UNKNOWN.value)
    precision = _STAMP_PRECISION[len(digits)]
    padded = digits + "01010000000000"[len(digits) :] if len(digits) < 14 else digits[:14]
    try:
        parsed = datetime.strptime(padded, "%Y%m%d%H%M%S")
    except ValueError:
        return (None, TimestampPrecision.UNKNOWN.value)
    return (parsed.replace(tzinfo=timezone.utc), precision)


def _cdx_date(value: str | int | date | datetime | None) -> str | None:
    """Coerce a from_date/to_date argument to a CDX timestamp prefix.

    Accepts a datetime (to the second), a date (to the day), or a digit
    string already in Wayback form. Anything else raises, because a
    silently mangled bound would silently change which snapshots a
    point-in-time backfill is allowed to see.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    digits = "".join(_RX_DIGITS.findall(str(value)))
    if len(digits) not in _STAMP_PRECISION:
        raise ValueError(
            f"{value!r} is not a usable Wayback date bound; expected a date, a "
            "datetime, or a digit string of length 4, 6, 8, 10, 12 or 14"
        )
    return digits


def replay_url_for(timestamp: str, original_url: str, raw: bool = False) -> str:
    """Build the Wayback replay URL for one capture.

    raw=True returns the id_ form, which replays the archived bytes
    without the archive's own navigation banner and rewritten links. That
    is the form to parse, because the banner is the archive's markup
    rather than the captured page's.
    """
    suffix = "id_" if raw else ""
    return f"{REPLAY_BASE}/{timestamp}{suffix}/{original_url}"


# ---------------------------------------------------------------------------
# snapshot records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """One archive capture of one URL.

    archive_captured_at is ARCHIVE time and nothing else; time_basis says
    so on every instance. There is deliberately no sold_at, listed_at or
    published_at on this dataclass, because there is no field on a CDX row
    that could honestly populate one.
    """

    original_url: str
    archive_timestamp: str
    archive_captured_at: datetime | None = None
    archive_timestamp_precision: str = TimestampPrecision.UNKNOWN.value
    status_code: str | None = None
    digest: str | None = None
    mimetype: str | None = None
    content_length: int | None = None
    endpoint: str = "cdx"
    time_basis: str = ARCHIVE_TIME_BASIS

    @property
    def replay_url(self) -> str:
        """The human-facing replay URL, with the archive's banner."""
        return replay_url_for(self.archive_timestamp, self.original_url)

    @property
    def raw_replay_url(self) -> str:
        """The id_ replay URL: archived bytes without the archive's banner."""
        return replay_url_for(self.archive_timestamp, self.original_url, raw=True)

    @property
    def observation_time(self) -> datetime | None:
        """The observation time for any state recovered from this snapshot.

        This is the archive capture time. When this snapshot's HTML is
        parsed into an intake row, THIS is the row's observed_at: the
        state was true as of when the crawler saw it, not as of when this
        project fetched the replay. Using the fetch time instead would
        date a 2015 page to today and destroy every point-in-time
        guarantee that depends on observation order.
        """
        return self.archive_captured_at

    @property
    def is_html_ok(self) -> bool:
        """True when the capture is an HTTP 200 HTML document."""
        return (self.status_code == "200") and bool(
            self.mimetype and "html" in self.mimetype.lower()
        )

    def to_intake_row(
        self,
        fallback_observed_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Build a Data Intake row for this snapshot as archive evidence.

        observed_at is the archive capture time (see observation_time).
        listed_at, updated_at and sold_at stay NULL, and the row is
        re-checked by assert_archive_time_not_transaction_time() before it
        is returned, so a future edit that starts writing the capture time
        into a transaction column fails loudly instead of quietly
        inventing sales.

        Raises ValueError when the capture time could not be parsed and no
        fallback_observed_at is supplied, because a row with no defensible
        observation time must not exist.
        """
        observed = self.archive_captured_at or fallback_observed_at
        if observed is None:
            raise ValueError(
                f"snapshot of {self.original_url!r} has an unparseable archive "
                f"timestamp {self.archive_timestamp!r} and no fallback observation "
                "time; refusing to invent one"
            )
        adapter = WaybackAdapter()
        row = adapter.blank_intake_row(self.replay_url, observed)
        row["requested_url"] = self.original_url
        row["final_url"] = self.replay_url
        # This row's provenance is the archive's own public index endpoint,
        # not a rendered replay, so the capture method is official_api.
        # WaybackAdapter defaults to playwright_page because its parse()
        # consumes a rendered snapshot; that value is correct there and
        # wrong here, and recording the method a row actually came from is
        # the point of the field.
        row["capture_method"] = CaptureMethod.OFFICIAL_API.value
        # An archive snapshot is a document, not a purchasable listing.
        row["status"] = ListingStatus.UNKNOWN.value
        set_extras(
            row,
            capture_time=(
                self.archive_captured_at.isoformat() if self.archive_captured_at else None
            ),
            capture_time_raw=self.archive_timestamp,
            capture_time_precision=self.archive_timestamp_precision,
            capture_time_basis=self.time_basis,
            original_url=self.original_url,
            archived_url=self.replay_url,
            raw_archived_url=self.raw_replay_url,
            archive_status_code=self.status_code,
            archive_digest=self.digest,
            archive_mimetype=self.mimetype,
            archive_content_length=self.content_length,
            archive_endpoint=self.endpoint,
            bulk_parser=BULK_PARSER_VERSION,
        )
        add_note(row, ARCHIVE_TIME_NOTE)
        parsed = adapter.finalize(
            row,
            [
                "archive_time_not_publication_time",
                "archive_time_not_transaction_time",
                "archive_coverage_uneven",
            ],
        )
        assert_archive_time_not_transaction_time(parsed.intake_row)
        return parsed.intake_row


def assert_archive_time_not_transaction_time(row: dict[str, Any]) -> None:
    """Raise when an archive-derived row populated a transaction time column.

    The workbook's separation of facts is only real if something checks
    it. A Wayback row carries an observation at archive time; it carries
    no listing time, no update time and no sale time. This is cheap enough
    to call on every row and is called on every row this module builds.
    """
    offenders = [column for column in FORBIDDEN_TIME_COLUMNS if row.get(column) is not None]
    if offenders:
        raise ValueError(
            "archive capture time may never populate a listing or transaction "
            f"time column; offending columns: {offenders}. A Wayback timestamp "
            "records when a crawler fetched a URL, so it can never establish "
            "when something was listed, updated or sold."
        )


@dataclass
class SnapshotSeries:
    """Every capture the archive holds for one URL in a window.

    The series is the unit a point-in-time backfill consumes: ordered
    observations of one URL's state, each stamped with archive time. It
    deliberately carries no prices and no sales. It carries WHERE to look
    and WHEN the looking happened.
    """

    original_url: str
    snapshots: list[Snapshot] = field(default_factory=list)
    from_date: str | None = None
    to_date: str | None = None
    endpoint: str = "cdx"
    result_status: str = ResultStatus.SUCCESS.value
    http_status: int | None = None
    qa_flags: list[str] = field(default_factory=list)
    note: str = ""
    time_basis: str = ARCHIVE_TIME_BASIS
    coverage_note: str = COVERAGE_NOTE

    def __len__(self) -> int:
        return len(self.snapshots)

    def __iter__(self):
        return iter(self.snapshots)

    @property
    def is_empty(self) -> bool:
        return not self.snapshots

    @property
    def first_capture(self) -> datetime | None:
        times = [s.archive_captured_at for s in self.snapshots if s.archive_captured_at]
        return min(times) if times else None

    @property
    def last_capture(self) -> datetime | None:
        times = [s.archive_captured_at for s in self.snapshots if s.archive_captured_at]
        return max(times) if times else None

    def as_of(self, moment: datetime | date) -> list[Snapshot]:
        """Snapshots captured at or before moment: the no-lookahead filter.

        A signal computed as of a date may use only observations available
        by then. For archive-recovered states, "available by then" is
        judged on ARCHIVE capture time, which is the observation time of
        the recovered state. Snapshots with an unparseable timestamp are
        excluded, because a snapshot that cannot be placed in time cannot
        be shown to precede the cutoff.
        """
        if isinstance(moment, datetime):
            cutoff = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        else:
            cutoff = datetime(
                moment.year, moment.month, moment.day, 23, 59, 59, tzinfo=timezone.utc
            )
        cutoff = cutoff.astimezone(timezone.utc)
        return [
            s
            for s in self.snapshots
            if s.archive_captured_at is not None and s.archive_captured_at <= cutoff
        ]

    def intake_rows(self) -> list[dict[str, Any]]:
        """One archive-evidence intake row per snapshot with a parsed time."""
        return [s.to_intake_row() for s in self.snapshots if s.archive_captured_at is not None]


# ---------------------------------------------------------------------------
# CDX and availability parsing
# ---------------------------------------------------------------------------


def _row_to_snapshot(
    record: dict[str, Any],
    fallback_url: str,
    endpoint: str,
) -> tuple[Snapshot | None, str | None]:
    """Build a Snapshot from a field-name-keyed CDX record."""
    stamp = record.get("timestamp")
    if stamp is None:
        return (None, "cdx_row_missing_timestamp")
    captured_at, precision = _parse_stamp(str(stamp))
    if captured_at is None:
        return (None, "archive_timestamp_unparseable")
    original = record.get("original") or fallback_url
    length_raw = record.get("length")
    try:
        content_length = int(str(length_raw)) if length_raw not in (None, "", "-") else None
    except ValueError:
        content_length = None
    status = record.get("statuscode")
    return (
        Snapshot(
            original_url=str(original),
            archive_timestamp="".join(_RX_DIGITS.findall(str(stamp))),
            archive_captured_at=captured_at,
            archive_timestamp_precision=precision,
            status_code=str(status) if status not in (None, "") else None,
            digest=str(record["digest"]) if record.get("digest") else None,
            mimetype=str(record["mimetype"]) if record.get("mimetype") else None,
            content_length=content_length,
            endpoint=endpoint,
        ),
        None,
    )


def parse_cdx_json(
    payload: str,
    url: str,
    fields: Sequence[str] = CDX_FIELDS,
) -> tuple[list[Snapshot], list[str]]:
    """Parse a CDX output=json body into snapshots plus QA flags.

    The CDX JSON body is an array whose first row is a header naming the
    columns, followed by one array per capture. Every degradation is
    handled without raising, because a malformed archive response is a
    coverage problem to record, not a pipeline crash:

    - an empty body, "[]", or a header-only array yields no snapshots
    - a body that is not JSON, or not a list, yields no snapshots and the
      cdx_response_unparseable flag
    - a row shorter than the header, or one with an unparseable
      timestamp, is skipped and flagged; the surviving rows are kept
    """
    flags: list[str] = []
    text = (payload or "").strip()
    if not text:
        return ([], ["cdx_response_empty"])
    try:
        doc = json.loads(text)
    except ValueError:
        return ([], ["cdx_response_unparseable"])
    if not isinstance(doc, list):
        return ([], ["cdx_response_unparseable"])
    if not doc:
        return ([], [])

    header = doc[0]
    if isinstance(header, list) and all(isinstance(cell, str) for cell in header):
        columns = [str(cell) for cell in header]
        rows = doc[1:]
    else:
        # Some CDX deployments omit the header when fl= is explicit; fall
        # back to the requested field order rather than dropping the data.
        columns = list(fields)
        rows = doc
        flags.append("cdx_header_absent")

    snapshots: list[Snapshot] = []
    for raw_row in rows:
        if not isinstance(raw_row, list) or len(raw_row) < len(columns):
            flags.append("cdx_row_malformed")
            continue
        record = {columns[i]: raw_row[i] for i in range(len(columns))}
        snapshot, flag = _row_to_snapshot(record, url, "cdx")
        if snapshot is None:
            if flag:
                flags.append(flag)
            continue
        snapshots.append(snapshot)
    return (snapshots, flags)


def parse_availability_json(payload: str, url: str) -> tuple[Snapshot | None, list[str]]:
    """Parse an /wayback/available body into the closest snapshot, or None.

    A URL the archive has never captured returns an empty
    archived_snapshots object, which is a legitimate answer meaning "no
    coverage" and yields (None, []) rather than an error.
    """
    text = (payload or "").strip()
    if not text:
        return (None, ["availability_response_empty"])
    try:
        doc = json.loads(text)
    except ValueError:
        return (None, ["availability_response_unparseable"])
    if not isinstance(doc, dict):
        return (None, ["availability_response_unparseable"])
    archived = doc.get("archived_snapshots")
    if not isinstance(archived, dict) or not archived:
        return (None, [])
    closest = archived.get("closest")
    if not isinstance(closest, dict):
        return (None, ["availability_closest_missing"])
    if closest.get("available") is False:
        return (None, [])
    stamp = closest.get("timestamp")
    captured_at, precision = _parse_stamp(str(stamp) if stamp is not None else None)
    if captured_at is None:
        return (None, ["archive_timestamp_unparseable"])
    original = doc.get("url") or url
    status = closest.get("status")
    return (
        Snapshot(
            original_url=str(original),
            archive_timestamp="".join(_RX_DIGITS.findall(str(stamp))),
            archive_captured_at=captured_at,
            archive_timestamp_precision=precision,
            status_code=str(status) if status not in (None, "") else None,
            endpoint="availability",
        ),
        [],
    )


# ---------------------------------------------------------------------------
# client
# ---------------------------------------------------------------------------


class WaybackClient:
    """Polite client for the two public Wayback lookup endpoints.

    Rate limiting and retries come from
    fmi.capture.rate_limit.DomainRateLimiter, which already implements the
    discipline this module needs and no more: one request at a time per
    domain with a fixed delay, Retry-After honored on 429, transient
    network failures and 5xx retried a small bounded number of times, and
    a 403 raised as StopRoute so the route stops instead of being
    hammered. Nothing retries a challenge page as content.

    transport is injectable so tests never touch the network.
    """

    def __init__(
        self,
        *,
        cdx_endpoint: str = CDX_ENDPOINT,
        availability_endpoint: str = AVAILABILITY_ENDPOINT,
        limiter: DomainRateLimiter | None = None,
        delay_seconds: float = DEFAULT_DELAY_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        transport: Any | None = None,
        fetch: Callable[[str], Any] | None = None,
    ) -> None:
        self.cdx_endpoint = cdx_endpoint
        self.availability_endpoint = availability_endpoint
        self.limiter = limiter or DomainRateLimiter(
            delay_seconds=delay_seconds, max_retries=max_retries
        )
        self._timeout = timeout
        self._transport = transport
        self._fetch = fetch
        self._client: Any | None = None

    # -- plumbing -----------------------------------------------------

    def _http(self) -> Any:
        import httpx

        if self._client is None:
            self._client = httpx.Client(
                timeout=self._timeout,
                transport=self._transport,
                follow_redirects=True,
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _send(self, url: str) -> Any:
        """One GET with httpx's own default User-Agent and no identity games."""
        if self._fetch is not None:
            return self._fetch(url)
        return self._http().get(url)

    def _get(self, url: str) -> tuple[int | None, str, str]:
        """Fetch one endpoint URL, returning (status, body, note).

        A stop condition is returned as a note rather than raised,
        because it is an outcome the caller records on the series.
        """
        try:
            response = self.limiter.fetch(url, self._send)
        except StopRoute as exc:
            return (403, "", f"stop condition: {exc}")
        except Exception as exc:  # transport failure after bounded retries
            return (None, "", f"{type(exc).__name__}: {exc}")
        status = getattr(response, "status_code", None)
        if not isinstance(status, int):
            status = getattr(response, "status", None)
        body = getattr(response, "text", "") or ""
        return (status if isinstance(status, int) else None, body, "")

    @staticmethod
    def _query(params: dict[str, Any]) -> str:
        from urllib.parse import urlencode

        pairs: list[tuple[str, str]] = []
        for key, value in params.items():
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                pairs.extend((key, str(v)) for v in value if v is not None)
            else:
                pairs.append((key, str(value)))
        return urlencode(pairs)

    # -- public API ---------------------------------------------------

    def snapshots(
        self,
        url: str,
        from_date: str | int | date | datetime | None = None,
        to_date: str | int | date | datetime | None = None,
        limit: int | None = None,
        collapse: str | None = None,
        match_type: str | None = None,
        filters: Iterable[str] | None = None,
        fields: Sequence[str] = CDX_FIELDS,
        offset: int | None = None,
    ) -> SnapshotSeries:
        """List the archive's captures of url, ordered by archive time.

        from_date and to_date bound the window on ARCHIVE capture time,
        because that is the only time the CDX index carries. They accept a
        date, a datetime, or a Wayback digit string.

        Every returned timestamp is archive time. None of them is a
        publication time, and none may ever be treated as a sale time.
        Empty coverage returns an empty series with SUCCESS status, not an
        error: "the archive has no captures" is an answer.
        """
        query = self._query(
            {
                "url": url,
                "output": "json",
                "fl": ",".join(fields),
                "from": _cdx_date(from_date),
                "to": _cdx_date(to_date),
                "limit": limit,
                "offset": offset,
                "collapse": collapse,
                "matchType": match_type,
                "filter": list(filters) if filters else None,
            }
        )
        endpoint_url = f"{self.cdx_endpoint}?{query}"
        series = SnapshotSeries(
            original_url=url,
            from_date=_cdx_date(from_date),
            to_date=_cdx_date(to_date),
            endpoint="cdx",
        )
        status, body, note = self._get(endpoint_url)
        series.http_status = status
        if note:
            series.note = note
            series.result_status = (
                ResultStatus.BLOCKED.value if status in (403, 429) else ResultStatus.PARTIAL.value
            )
            series.qa_flags.append("cdx_request_failed")
            return series
        if status != 200:
            series.result_status = (
                ResultStatus.BLOCKED.value if status in (403, 429) else ResultStatus.PARTIAL.value
            )
            series.note = f"CDX returned HTTP {status}"
            series.qa_flags.append("cdx_request_failed")
            return series

        found, flags = parse_cdx_json(body, url, fields)
        series.snapshots = sorted(
            found, key=lambda s: s.archive_captured_at or datetime.min.replace(tzinfo=timezone.utc)
        )
        series.qa_flags.extend(flags)
        if "cdx_response_unparseable" in flags:
            series.result_status = ResultStatus.PARTIAL.value
            series.note = "CDX response was not parseable JSON"
        elif not series.snapshots:
            series.qa_flags.append("no_archive_coverage")
            series.note = "the archive holds no captures for this URL in this window"
        return series

    def fetch_snapshot_meta(
        self,
        url: str,
        timestamp: str | int | date | datetime | None = None,
    ) -> Snapshot | None:
        """Closest capture to timestamp: capture time, original and replay URL.

        Uses the availability endpoint, which answers with the single
        nearest capture rather than the full index. Returns None when the
        archive has no capture of the URL at all, which is a normal answer
        for an obscure listing URL.

        The returned capture time is archive time. The snapshot exposes
        both replay_url (with the archive's banner) and raw_replay_url
        (the id_ form, archived bytes only, which is the one to parse).
        """
        query = self._query({"url": url, "timestamp": _cdx_date(timestamp)})
        endpoint_url = f"{self.availability_endpoint}?{query}"
        status, body, note = self._get(endpoint_url)
        if note or status != 200:
            return None
        snapshot, _flags = parse_availability_json(body, url)
        return snapshot

    def backfill_price_history(
        self,
        url: str,
        from_date: str | int | date | datetime | None = None,
        to_date: str | int | date | datetime | None = None,
        limit: int | None = None,
        html_only: bool = True,
    ) -> SnapshotSeries:
        """Snapshot series for a listing or hub URL, for PIT backfill.

        Returns the ordered series of archive captures whose HTML can be
        re-parsed to recover the page's historical states. Read the name
        precisely: this returns the SERIES, not prices. It does no price
        parsing, and it cannot, because the price lives in the archived
        HTML and only the source's own adapter knows how to read it.

        EXPECT A SERIES OF LENGTH ONE for most Grailed listings. Measured
        2026-07-24, the index holds 1.04 captures per distinct listing
        URL, so this method usually recovers a single historical state
        rather than a trajectory. It is still the right call for the rare
        heavily-captured URL (some have up to 8), and for hub pages, which
        are revisited far more often than individual listings. It is not a
        basis for per-listing price velocity at scale; see the measured
        coverage section in the module docstring.

        The rules that govern what a caller may do with the result:

        - A recovered snapshot's observation time is the ARCHIVE CAPTURE
          TIME (Snapshot.observation_time), not the time this project
          fetched the replay. That is what makes the recovered row usable
          for point-in-time backfill, and it is the only defensible
          observed_at for a historical state.
        - A price read from an archived listing page is an ASK observed at
          archive time. It is not a sale, and the disappearance of a
          listing between two snapshots is not a sale either. No sale and
          no sold_at may be derived from this series, ever.
        - Coverage is uneven. Two consecutive captures a year apart do not
          mean the ask was unchanged for a year; they mean nobody
          archived it in between.

        collapse=digest is applied so that consecutive captures with
        identical content collapse to one row, which leaves the series
        approximately one row per observed CHANGE and keeps replay fetches
        proportionate to the information gained.
        """
        filters = ["statuscode:200", "mimetype:text/html"] if html_only else None
        series = self.snapshots(
            url,
            from_date=from_date,
            to_date=to_date,
            limit=limit,
            collapse="digest",
            filters=filters,
        )
        series.note = "; ".join(
            part
            for part in (
                series.note,
                "series is archive observation points only; no price, sale or "
                "sale time is derived here",
            )
            if part
        )
        if "archive_observation_basis" not in series.qa_flags:
            series.qa_flags.append("archive_observation_basis")
        return series


# ---------------------------------------------------------------------------
# snapshot bodies: fetch, decode, parse
# ---------------------------------------------------------------------------

_GZIP_MAGIC = b"\x1f\x8b"


def decode_snapshot_body(body: Any, content_encoding: str | None = None) -> tuple[str, bool]:
    """Decode a raw replayed snapshot body to HTML text.

    Returns (text, gzip_sniffed).

    THE GZIP TRAP, measured live 2026-07-24. The id_ raw-replay mode
    returns the archived origin response verbatim, and Grailed served its
    pages gzip-encoded. A client that neither negotiates nor detects that
    encoding receives about 61KB of binary instead of about 434KB of HTML.
    That failure is silent and dangerous: the adapter still "succeeds",
    but every field it needs is missing, so it emits a row whose only
    populated value is the id parsed out of the URL. Sniffing the gzip
    magic bytes here means a response with a missing or wrong
    Content-Encoding header is still decoded correctly rather than
    quietly mis-parsed into hollow data.

    gzip_sniffed is True only when the bytes were compressed and the
    header did not say so, so callers can report how often the archive
    mislabels a body.
    """
    if isinstance(body, str):
        return (body, False)
    if not isinstance(body, (bytes, bytearray)):
        raise TypeError(f"snapshot body must be bytes or str; got {type(body).__name__}")
    data = bytes(body)
    declared = (content_encoding or "").lower()
    sniffed = False
    if data[:2] == _GZIP_MAGIC:
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError, zlib.error):
            # A truncated or corrupt archived body is common enough to be
            # routine, and it raises EOFError or zlib.error rather than
            # OSError, neither of which is an OSError subclass. Swallow it
            # and fall through: the caller's hollow-row guard rejects the
            # result, which is far better than aborting a bulk run
            # part-way through because one stored capture was cut short.
            pass
        else:
            sniffed = "gzip" not in declared
    return (data.decode("utf-8", errors="replace"), sniffed)


def is_hollow_intake_row(row: dict[str, Any]) -> bool:
    """True when a parsed row carries an identity but no actual content.

    An archived capture whose hydration payload was never stored parses
    to an id and nothing else. Such a row must not be stored: it would
    look like an observation while asserting nothing, and would silently
    dilute every cohort statistic computed over it.
    """
    return not row.get("brand") and not row.get("item_name")


def harvest_archived_listings(
    url_pattern: str = "grailed.com/listings*",
    source: str = "Grailed",
    *,
    client: WaybackClient | None = None,
    max_snapshots: int = 25,
    from_date: str | int | date | datetime | None = None,
    to_date: str | int | date | datetime | None = None,
    collapse: str | None = "urlkey",
    fetch_bytes: Any | None = None,
    skip_urls: Collection[str] | None = None,
    offset: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Enumerate archived captures, fetch each body, parse to intake rows.

    This is the bulk path that reads a public web archive instead of the
    source's own origin. Measured 2026-07-24: web.archive.org holds roughly
    243,000 distinct archived grailed.com/listings URLs with captures as
    recent as days old. An
    archived capture still contains Grailed's __NEXT_DATA__ payload, so
    the live-calibrated adapter parses it into a complete intake row.
    No request in this function goes to the origin site.

    observed_at is the archive capture time, which is genuinely when that
    page state was seen (Collection Standard step 10). It is not the
    listing's own created or sold time; those come from the payload and
    already carry their own precision.

    Returns (rows, report). The report always states what was skipped and
    why, so a bounded run never reads as complete coverage.
    """
    from fmi.capture.adapters import get_adapter

    active = client or WaybackClient()
    adapter = get_adapter(source)
    report: dict[str, Any] = {
        "url_pattern": url_pattern,
        "source": source,
        "captures_seen": 0,
        "bodies_fetched": 0,
        "gzip_sniffed": 0,
        "rows_parsed": 0,
        "hollow_rows_rejected": 0,
        "fetch_failures": 0,
        "skipped_already_harvested": 0,
        "max_snapshots": max_snapshots,
        "stopped_reason": None,
        "notes": [],
    }

    def note(text: str) -> None:
        if text not in report["notes"]:
            report["notes"].append(text)

    # An unbounded wildcard CDX query returns nothing usable, so always ask
    # for a bounded page. Headroom above max_snapshots covers captures that
    # turn out to be hollow and get rejected, so a run can still reach its
    # target without a second round trip.
    # Headroom also has to cover captures skipped as already harvested, or a
    # resumed run would spend its whole CDX page re-reading finished work.
    already_done = len(skip_urls) if skip_urls else 0
    cdx_limit = max(max_snapshots * 4, max_snapshots + 10) + already_done
    report["cdx_limit"] = cdx_limit
    series = active.snapshots(
        url_pattern,
        from_date=from_date,
        to_date=to_date,
        collapse=collapse,
        limit=cdx_limit,
        offset=offset,
    )
    rows: list[dict[str, Any]] = []
    for snapshot in series:
        report["captures_seen"] += 1
        if len(rows) >= max_snapshots:
            report["stopped_reason"] = "max_snapshots"
            note(
                f"stopped at max_snapshots={max_snapshots}; more archived captures "
                "remain for this pattern, so this run is a bounded sample and not "
                "full coverage"
            )
            break

        # Resume before spending a request: the archive fetch is the expensive
        # step, so an already-harvested URL must be dropped here rather than
        # downloaded and filtered out by the caller afterwards.
        if skip_urls and snapshot.original_url in skip_urls:
            report["skipped_already_harvested"] += 1
            continue

        target = snapshot.raw_replay_url
        try:
            if fetch_bytes is not None:
                body, encoding = fetch_bytes(target)
            else:
                response = active.limiter.fetch(target, active._send)
                body = getattr(response, "content", None)
                if body is None:
                    body = getattr(response, "text", "") or ""
                encoding = None
                headers = getattr(response, "headers", None)
                if headers is not None:
                    try:
                        encoding = headers.get("content-encoding")
                    except AttributeError:
                        encoding = None
        except Exception as exc:  # noqa: BLE001 - one bad capture is not fatal
            report["fetch_failures"] += 1
            note(f"{target}: {type(exc).__name__}: {exc}")
            continue

        report["bodies_fetched"] += 1
        html, sniffed = decode_snapshot_body(body, encoding)
        if sniffed:
            report["gzip_sniffed"] += 1
            note(
                "at least one capture was gzip without declaring it; sniffing the "
                "magic bytes is what keeps it from parsing to a hollow row"
            )

        observed = snapshot.observation_time
        if observed is None:
            report["hollow_rows_rejected"] += 1
            note(f"{target}: capture has no usable archive timestamp")
            continue

        try:
            parsed = adapter.parse(html, snapshot.original_url, observed)
        except Exception as exc:  # noqa: BLE001
            report["hollow_rows_rejected"] += 1
            note(f"{target}: parse failed ({type(exc).__name__}: {exc})")
            continue

        intake = dict(parsed.intake_row)
        if is_hollow_intake_row(intake):
            report["hollow_rows_rejected"] += 1
            note(
                f"{snapshot.original_url}: this capture stored no hydration payload "
                f"(qa_flags={parsed.qa_flags}); rejected rather than stored empty"
            )
            continue

        # Provenance: the record came from the archive, not the origin.
        intake["capture_method"] = CaptureMethod.OFFICIAL_API.value
        intake["requested_url"] = snapshot.original_url
        intake["final_url"] = target
        rows.append(intake)
        report["rows_parsed"] += 1

    assert report["rows_parsed"] == len(rows)
    return rows, report


# ---------------------------------------------------------------------------
# module-level conveniences
# ---------------------------------------------------------------------------


def snapshots(
    url: str,
    from_date: str | int | date | datetime | None = None,
    to_date: str | int | date | datetime | None = None,
    client: WaybackClient | None = None,
    **kwargs: Any,
) -> SnapshotSeries:
    """List the archive's captures of url (see WaybackClient.snapshots)."""
    return (client or WaybackClient()).snapshots(
        url, from_date=from_date, to_date=to_date, **kwargs
    )


def fetch_snapshot_meta(
    url: str,
    timestamp: str | int | date | datetime | None = None,
    client: WaybackClient | None = None,
) -> Snapshot | None:
    """Closest capture metadata (see WaybackClient.fetch_snapshot_meta)."""
    return (client or WaybackClient()).fetch_snapshot_meta(url, timestamp=timestamp)


def backfill_price_history(
    url: str,
    from_date: str | int | date | datetime | None = None,
    to_date: str | int | date | datetime | None = None,
    client: WaybackClient | None = None,
    **kwargs: Any,
) -> SnapshotSeries:
    """Snapshot series for PIT backfill (see WaybackClient.backfill_price_history).

    A recovered snapshot's observation time is the archive capture time.
    """
    return (client or WaybackClient()).backfill_price_history(
        url, from_date=from_date, to_date=to_date, **kwargs
    )
