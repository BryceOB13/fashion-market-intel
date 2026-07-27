"""Human-in-the-loop capture bridge (Collection Standard sheet).

Why this module exists: for some sources there is no automated page
route, and pages are read only when a person loads them. This module uses
only standard, transparent collection
methods. It moves the fetch itself into a real human's own browser, where
the human is an ordinary visitor of the site, and keeps every downstream
compliance guarantee the automated path has:

- step 1: the same scope gate with default deny, and an allowed
  access_basis recorded in capture_runs before anything is accepted.
- step 4: the browser profile name and whether authentication was used
  are recorded on the run.
- step 5: the requested URL, the canonical link and the page
  classification are recorded, and a challenge or error page becomes a
  failed observation, never content.
- step 8: the artifact bundle (raw HTML, visible text) is written
  atomically with SHA-256 hashes before an observation is marked
  successful.
- step 10: the observation time is the moment the human's browser
  rendered the page, captured before parsing, and imprecise timestamps
  keep their precision fields.
- step 14: source, final URL, observation time, status classification
  and at least one identity field are validated before a row is
  accepted, and every outcome including each failure is persisted to
  capture_runs so nothing is silently dropped.

The division of labor: this module decides what to open and in what
order (next_targets) and does all classification, parsing, validation
and storage; the human's browser produces the page HTML. Handover is
source agnostic. A page saved as .html, a directory of saved pages, a
pasted page, or HTML handed over by a browser extension all enter
through the same ingest_page path, and the never-rules of the adapters
(an ask is never turned into a sale, missing fields stay null) apply
unchanged because the same adapters do the parsing.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from html import unescape
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from fmi.capture.adapters import get_adapter
from fmi.capture.adapters.base import visible_text
from fmi.capture.artifacts import ArtifactBundle
from fmi.capture.browser import PageClass, classify_page
from fmi.capture.envelope import new_run
from fmi.capture.imports.intake_csv import to_models, validate_rows
from fmi.capture.scope_gate import ScopeError, classify_url
from fmi.vocab.controlled_values import (
    AccessBasis,
    CaptureMethod,
    ResultStatus,
    SourceRecordType,
)

__all__ = [
    "HITL_SCOPE_REGISTRY",
    "SOURCE_BY_HOST",
    "HitlPage",
    "HitlResult",
    "extract_canonical",
    "infer_source",
    "ingest_directory",
    "ingest_html_file",
    "ingest_page",
    "next_targets",
]

# Host to adapter SOURCE name. Keys match the exact host or any
# subdomain of it. A host that is not listed has no adapter, and an
# unknown host is refused rather than parsed with a guessed adapter:
# the wrong adapter would silently produce wrong fields.
SOURCE_BY_HOST: dict[str, str] = {
    "grailed.com": "Grailed",
    "goat.com": "GOAT",
    "vestiairecollective.com": "Vestiaire",
    "poshmark.com": "Poshmark",
    "depop.com": "Depop",
    "therealreal.com": "The RealReal",
    "vogue.com": "Vogue Runway",
    "vinted.com": "Vinted",
    "vinted.fr": "Vinted",
    "vinted.de": "Vinted",
    "vinted.nl": "Vinted",
    "mercari.com": "Mercari",
    "mercari.jp": "Mercari",
    "jp.mercari.com": "Mercari",
    # ssense.com is deliberately absent: the source is retired (owner
    # requires live sources; the archive route is closed). The way back is
    # the affiliate product feed, which enters under its own access basis
    # -- authorized export, not public page. SsenseAdapter stays calibrated
    # and dormant in adapters/ssense.py until that feed exists.
}

# Step 1 scope gate registry for human-driven capture. Every host here
# is a public listing or product page a visitor can open in a normal
# browser, which is the same access basis the automated path used before
# the network block; being signed in to one's own account does not
# change the basis, and is recorded separately as the step 4
# authentication flag. Anything unlisted is denied by default.
HITL_SCOPE_REGISTRY: dict[str, str] = {
    host: AccessBasis.PUBLIC_PAGE_PERMITTED.value for host in SOURCE_BY_HOST
}

# Human handover is not a Playwright run, so the controlled capture
# method is manual_entry: a human-entered record with page evidence.
HITL_CAPTURE_METHOD = CaptureMethod.MANUAL_ENTRY.value

# Only these record types produce resale_listings / listing_snapshots
# rows; an article or collection review is stored as an observation only.
_LISTING_RECORD_TYPES = frozenset(
    {
        SourceRecordType.LISTING.value,
        SourceRecordType.PRODUCT.value,
        SourceRecordType.VARIANT_MARKET.value,
    }
)

_TIMESTAMP_COLUMNS = (
    "observed_at",
    "listed_at",
    "updated_at",
    "sold_at",
    "last_active_at",
    "first_sold_at",
)
_DECIMAL_COLUMNS = (
    "asking_price",
    "original_price",
    "sold_price",
    "shipping_price",
    "lowest_ask",
    "highest_bid",
)
_COUNT_COLUMNS = ("likes_count", "comments_count")

_RX_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_RX_LINK_TAG = re.compile(r"<link\b[^>]*>", re.I)
_RX_REL_CANONICAL = re.compile(r"""rel\s*=\s*["']?canonical\b""", re.I)
_RX_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Attach UTC to a naive datetime; timezone-aware values pass through."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _parse_iso(value: Any) -> datetime | None:
    """Parse an ISO 8601 string (Z accepted) into an aware datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _as_utc(value)
    try:
        return _as_utc(datetime.fromisoformat(str(value).strip().replace("Z", "+00:00")))
    except ValueError:
        return None


def extract_title(html: str) -> str:
    """The page title, or an empty string. Feeds challenge detection."""
    match = _RX_TITLE.search(html or "")
    return unescape(match.group(1)).strip() if match else ""


def extract_canonical(html: str) -> str | None:
    """The href of link rel="canonical", or None (step 5, canonical link)."""
    for tag in _RX_LINK_TAG.findall(html or ""):
        if not _RX_REL_CANONICAL.search(tag):
            continue
        href = _RX_HREF.search(tag)
        if href:
            value = unescape(href.group(1)).strip()
            if value:
                return value
    return None


def infer_source(url: str | None) -> str | None:
    """Adapter SOURCE name for a URL host, or None when unrecognized.

    Matching is by exact host or subdomain. None means the page cannot
    be parsed: guessing an adapter would produce confidently wrong
    fields, so the caller must refuse the handover instead.
    """
    if not url or not isinstance(url, str):
        return None
    host = (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    if not host:
        return None
    best: tuple[int, str] | None = None
    for pattern, source in SOURCE_BY_HOST.items():
        if host == pattern or host.endswith("." + pattern):
            candidate = (len(pattern), source)
            if best is None or candidate[0] > best[0]:
                best = candidate
    return best[1] if best else None


@dataclass
class HitlPage:
    """One page handed over by a human, from any surface.

    observed_at is the moment the human's browser rendered the page, not
    the moment this process parsed it (step 10: capture the browser
    observation time before parsing). It defaults to now in UTC for a
    live handover, and it must be set explicitly when the page was saved
    minutes or hours earlier, because the default would then be wrong.
    observed_at_basis records which of the two happened.

    profile_name and authenticated are the step 4 identity record: the
    named browser profile the human used and whether they were signed in.
    surface records how the HTML arrived (live browser, saved file,
    paste, extension) and is carried into the run manifest.
    """

    url: str
    html: str
    observed_at: datetime | None = None
    http_status: int | None = None
    profile_name: str | None = None
    authenticated: bool = False
    notes: str | None = None
    surface: str = "human_browser"
    observed_at_basis: str | None = None

    def __post_init__(self) -> None:
        if self.observed_at is None:
            self.observed_at = _now()
            if self.observed_at_basis is None:
                self.observed_at_basis = "ingest_time"
        else:
            self.observed_at = _as_utc(self.observed_at)
            if self.observed_at_basis is None:
                self.observed_at_basis = "explicit"

    @property
    def content_sha256(self) -> str:
        """SHA-256 of the handed-over HTML, the dedupe and evidence key."""
        return hashlib.sha256((self.html or "").encode("utf-8")).hexdigest()


@dataclass
class HitlResult:
    """Outcome of one handover.

    outcome is one of success, challenge, error, validation_failed or
    unchanged. Every outcome except a refused handover (no URL, unknown
    host) also leaves a capture_runs row behind.
    """

    outcome: str
    observation_id: str | None = None
    listing_id: str | None = None
    content_sha256: str | None = None
    qa_flags: list[str] = field(default_factory=list)
    message: str = ""
    capture_id: str | None = None
    source: str | None = None
    url: str | None = None

    @property
    def ok(self) -> bool:
        return self.outcome == "success"


def ingest_page(
    conn: Any,
    page: HitlPage,
    source: str | None = None,
    artifacts_root: "Path | str | None" = None,
) -> HitlResult:
    """Ingest one human-supplied page through the full compliant path.

    Order of operations, which is the compliance order: resolve the
    source and the access basis (step 1), dedupe by content hash, decide
    whether the page is content at all (step 5), write the hashed
    artifact bundle (step 8), parse with the versioned source adapter
    (step 9), validate the row (step 14), then persist the run and the
    observation, listing and snapshot rows.

    A challenge or error page is never parsed. Its evidence bundle is
    still written and its hash recorded on a failed run, because a block
    is a real observation about the route, but it produces no content
    rows and is not retried as if it were content.
    """
    url = (page.url or "").strip()
    if not url:
        return HitlResult(
            outcome="error",
            content_sha256=page.content_sha256,
            message=(
                "No source URL for this page. Identity requires a real source URL "
                "(step 14: final URL plus at least one identity field), so the page "
                "is refused rather than stored under a guessed URL."
            ),
        )

    if not (page.html or "").strip():
        return HitlResult(
            outcome="error",
            url=url,
            message=(
                "Empty page handover: no HTML was supplied, so there is nothing to "
                "classify, hash or parse. Re-open the page in the browser and hand "
                "over the rendered source."
            ),
        )

    resolved_source = source or infer_source(url)
    if not resolved_source:
        return HitlResult(
            outcome="error",
            content_sha256=page.content_sha256,
            url=url,
            message=(
                f"No adapter is registered for the host of {url!r}. Known hosts: "
                f"{', '.join(sorted(SOURCE_BY_HOST))}. The page is refused rather "
                "than parsed with a guessed adapter, and nothing is written because "
                "a capture_runs row needs a known source and access basis (step 1)."
            ),
        )

    try:
        access_basis = classify_url(url, HITL_SCOPE_REGISTRY)
    except ScopeError as exc:
        return HitlResult(
            outcome="error",
            content_sha256=page.content_sha256,
            source=resolved_source,
            url=url,
            message=f"Scope gate denied this page (step 1 default deny): {exc}",
        )

    observed_at = _as_utc(page.observed_at or _now())
    content_sha256 = page.content_sha256
    canonical_url = extract_canonical(page.html)
    manifest = _base_manifest(page, url, resolved_source, canonical_url, content_sha256)

    duplicate = _find_existing_observation(conn, content_sha256)
    if duplicate is not None:
        run = new_run(
            resolved_source,
            HITL_CAPTURE_METHOD,
            access_basis,
            query_manifest={**manifest, "duplicate_of": duplicate["observation_id"]},
        )
        run.complete(ResultStatus.SKIPPED)
        run.persist(conn)
        return HitlResult(
            outcome="unchanged",
            observation_id=duplicate["observation_id"],
            listing_id=duplicate["source_record_id"],
            content_sha256=content_sha256,
            capture_id=run.capture_id,
            source=resolved_source,
            url=url,
            message=(
                "Identical page content already observed "
                f"(observation {duplicate['observation_id']}); no duplicate "
                "snapshot written. The handover is recorded as a skipped run."
            ),
        )

    run = new_run(
        resolved_source, HITL_CAPTURE_METHOD, access_basis, query_manifest=dict(manifest)
    )
    observation_id = str(uuid.uuid4())

    # Step 5: classify before parsing. A missing HTTP status is not
    # evidence of failure here, because a human's browser rendered the
    # page and the status may simply not have been handed over; the
    # challenge markers in the title and head are still scanned, so a
    # block page is still caught and is never treated as content.
    status_for_classification = page.http_status if page.http_status is not None else 200
    page_class = classify_page(
        status_for_classification, page.html or "", extract_title(page.html)
    )

    bundle = ArtifactBundle(
        resolved_source, observation_id, observed_date=observed_at.date(), root=artifacts_root
    )
    artifact = bundle.write(raw_html=page.html, visible_text=visible_text(page.html))
    manifest = {
        **manifest,
        "page_class": page_class.value,
        "artifact_dir": artifact.observation_dir,
        "raw_html_path": artifact.raw_html_path,
        "visible_text_path": artifact.visible_text_path,
    }

    if page_class is not PageClass.CONTENT:
        status = (
            ResultStatus.BLOCKED
            if page_class is PageClass.CHALLENGE
            else ResultStatus.VALIDATION_FAILED
        )
        run.query_manifest_json = {**manifest, "stop_reason": page_class.value}
        run.complete(status)
        run.persist(conn)
        outcome = "challenge" if page_class is PageClass.CHALLENGE else "error"
        return HitlResult(
            outcome=outcome,
            content_sha256=content_sha256,
            qa_flags=[f"page_class_{page_class.value}"],
            capture_id=run.capture_id,
            source=resolved_source,
            url=url,
            message=(
                f"Page classified as {page_class.value}, so it was not parsed. "
                "A block or error page is a failed observation for this route, "
                "never content, and is not retried as content. The evidence "
                f"bundle is kept at {artifact.observation_dir}."
            ),
        )

    adapter = get_adapter(resolved_source)
    try:
        parsed = adapter.parse(page.html, url, observed_at)
    except Exception as exc:  # adapter contract or malformed payload
        run.query_manifest_json = {**manifest, "parse_error": f"{type(exc).__name__}: {exc}"}
        run.complete(ResultStatus.VALIDATION_FAILED)
        run.persist(conn)
        return HitlResult(
            outcome="validation_failed",
            content_sha256=content_sha256,
            capture_id=run.capture_id,
            source=resolved_source,
            url=url,
            message=(
                f"Adapter {resolved_source} could not parse this page: "
                f"{type(exc).__name__}: {exc}. Evidence kept at "
                f"{artifact.observation_dir}."
            ),
        )

    row = dict(parsed.intake_row)
    # The human supplied the page, so the row's capture context is
    # manual_entry with page evidence, not a Playwright page capture.
    row["capture_method"] = HITL_CAPTURE_METHOD
    row["raw_html_path"] = artifact.raw_html_path
    row["screenshot_path"] = None
    _append_note(row, _handover_note(page))

    report = validate_rows([row])
    qa_flags = list(parsed.qa_flags)
    if not report.ok:
        messages = [
            f"{err.column or 'row'}: {err.message}" for err in report.errors
        ]
        run.query_manifest_json = {**manifest, "validation_errors": messages, "qa_flags": qa_flags}
        run.complete(ResultStatus.VALIDATION_FAILED)
        run.persist(conn)
        return HitlResult(
            outcome="validation_failed",
            content_sha256=content_sha256,
            qa_flags=qa_flags,
            capture_id=run.capture_id,
            source=resolved_source,
            url=url,
            message="Row rejected by intake validation (step 14): " + "; ".join(messages),
        )

    listing_key = row.get("listing_id") or row.get("product_id")
    record_type = row.get("source_record_type")
    write_listing_rows = (
        record_type in _LISTING_RECORD_TYPES and bool(listing_key) and bool(row.get("item_name"))
    )
    if not write_listing_rows and record_type in _LISTING_RECORD_TYPES:
        qa_flags.append("listing_rows_skipped_missing_key_or_name")

    run.query_manifest_json = {
        **manifest,
        "qa_flags": qa_flags,
        "adapter": f"{adapter.SOURCE}:{adapter.ADAPTER_VERSION}",
        "observation_id": observation_id,
        "listing_id": listing_key,
        "wrote_listing_rows": write_listing_rows,
    }
    run.complete(ResultStatus.SUCCESS)
    run.persist(conn)

    _insert_observation(
        conn,
        observation_id=observation_id,
        capture_id=run.capture_id,
        row=row,
        page=page,
        observed_at=observed_at,
        canonical_url=canonical_url,
        artifact=artifact,
        source_record_id=str(listing_key) if listing_key else observation_id,
    )
    if write_listing_rows:
        extra_flags = _insert_listing_rows(conn, row, str(listing_key), observed_at)
        qa_flags.extend(extra_flags)

    return HitlResult(
        outcome="success",
        observation_id=observation_id,
        listing_id=str(listing_key) if listing_key else None,
        content_sha256=artifact.content_sha256,
        qa_flags=qa_flags,
        capture_id=run.capture_id,
        source=resolved_source,
        url=url,
        message=f"Ingested {resolved_source} page as observation {observation_id}.",
    )


def ingest_html_file(
    conn: Any,
    path: "Path | str",
    url: str | None = None,
    *,
    source: str | None = None,
    artifacts_root: "Path | str | None" = None,
    **kw: Any,
) -> HitlResult:
    """Ingest one saved .html file from the human's browser.

    The URL is taken from the url argument, then from a sidecar .url or
    .json file next to the page, then from the page's own
    link rel="canonical". When none of those establishes a URL the file
    is refused with outcome error: identity requires a real source URL
    (step 14) and a guessed one would corrupt provenance.

    When observed_at is not supplied it defaults to the file's
    modification time, which is when the human's browser wrote the page,
    rather than to now (step 10: the observation time is the browser's,
    not the parser's). An explicit observed_at always wins.
    """
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        return HitlResult(
            outcome="error", message=f"No such HTML file: {file_path}", url=url
        )
    html = file_path.read_text(encoding="utf-8", errors="replace")

    sidecar = _sidecar_metadata(file_path)
    resolved_url = url or sidecar.get("url") or extract_canonical(html)
    if not resolved_url:
        return HitlResult(
            outcome="error",
            content_sha256=hashlib.sha256(html.encode("utf-8")).hexdigest(),
            message=(
                f"Could not establish a source URL for {file_path.name}: no url "
                "argument, no sidecar .url or .json file, and no link "
                "rel=\"canonical\" in the page. Identity requires a real source "
                "URL (step 14), so the file is refused rather than guessed at."
            ),
        )

    page_kwargs: dict[str, Any] = {"surface": "saved_html_file"}
    for key in ("observed_at", "http_status", "profile_name", "authenticated", "notes"):
        if key in sidecar:
            page_kwargs[key] = sidecar[key]
    page_kwargs.update(kw)
    if page_kwargs.get("observed_at") is None:
        page_kwargs["observed_at"] = datetime.fromtimestamp(
            file_path.stat().st_mtime, tz=timezone.utc
        )
        page_kwargs["observed_at_basis"] = "file_mtime"

    page = HitlPage(url=str(resolved_url), html=html, **page_kwargs)
    return ingest_page(conn, page, source=source, artifacts_root=artifacts_root)


def ingest_directory(
    conn: Any,
    directory: "Path | str",
    pattern: str = "*.html",
    url_map: dict[str, str] | None = None,
    *,
    source: str | None = None,
    artifacts_root: "Path | str | None" = None,
    **kw: Any,
) -> list[HitlResult]:
    """Ingest every matching saved page in a directory, in name order.

    url_map maps a file name, stem or full path to its source URL, for
    the case where the human saved pages without sidecars. Files whose
    URL cannot be established come back as error results instead of
    aborting the batch, so one unlabeled file never blocks the rest.
    """
    root = Path(directory).expanduser()
    if not root.is_dir():
        return [HitlResult(outcome="error", message=f"No such directory: {root}")]
    results: list[HitlResult] = []
    for file_path in sorted(root.glob(pattern)):
        if not file_path.is_file():
            continue
        results.append(
            ingest_html_file(
                conn,
                file_path,
                url=_lookup_url(url_map, file_path),
                source=source,
                artifacts_root=artifacts_root,
                **kw,
            )
        )
    return results


def next_targets(
    conn: Any, source: str | None = None, limit: int = 10
) -> list[dict[str, Any]]:
    """The human-facing worklist: what to open next, in priority order.

    Pulls from fmi.capture.queue.FetchQueue, which owns priority,
    incremental refresh, budgets and circuit breakers. Each target keeps
    the queue row's own fields (queue_id, url_kind, priority,
    entity_hint, state, attempts, last_success_at) and adds why: a plain
    sentence saying what put this URL next, so the human is told what to
    open rather than being handed a bare list.

    This peeks; it does not claim. A human may not open every URL they
    are shown, and claiming here would strand rows in flight. The claim
    belongs with the caller that actually hands a page back. When the
    queue module is not installed this returns an empty list instead of
    inventing a worklist of its own.
    """
    try:
        # import_module, not "from fmi.capture import queue": the latter
        # reads the attribute already bound on the parent package, which
        # makes the resolved module impossible to substitute.
        queue_module = importlib.import_module("fmi.capture.queue")
    except ImportError:
        return []
    fetch_queue_cls = getattr(queue_module, "FetchQueue", None)
    if fetch_queue_cls is None:
        return []
    try:
        queue = fetch_queue_cls(conn)
    except TypeError:
        queue = fetch_queue_cls()

    items: Iterable[Any] | None = None
    # candidates() is the non-mutating frontier read; the other names are
    # tolerated so a queue revision that renames it still produces a
    # worklist. claim() is deliberately not called from here.
    for method_name in ("candidates", "next_targets", "peek", "pending"):
        method = getattr(queue, method_name, None)
        if method is None:
            continue
        try:
            items = method(source=source, limit=limit)
        except TypeError:
            items = method(limit) if source is None else method(source, limit)
        break
    if items is None:
        return []
    return [_normalize_target(item, source) for item in items][: max(int(limit), 0)]


# ---------------------------------------------------------------------------
# internals
# ---------------------------------------------------------------------------


def _base_manifest(
    page: HitlPage,
    url: str,
    source: str,
    canonical_url: str | None,
    content_sha256: str,
) -> dict[str, Any]:
    """Run manifest for a human handover (steps 4, 5 and 10 records)."""
    return {
        "mode": "human_in_the_loop",
        "reason": (
            "this source is not fetched automatically; "
            "the page was rendered in a human's own browser"
        ),
        "surface": page.surface,
        "source": source,
        "requested_url": url,
        "canonical_url": canonical_url,
        "http_status": page.http_status,
        "profile_name": page.profile_name,
        "authenticated": bool(page.authenticated),
        "observed_at": _as_utc(page.observed_at or _now()).isoformat(),
        "observed_at_basis": page.observed_at_basis,
        "content_sha256": content_sha256,
        "notes": page.notes,
        "evasion": "standard_fixed_context",
    }


def _handover_note(page: HitlPage) -> str:
    parts = [
        "human-in-the-loop handover",
        f"surface={page.surface}",
        f"profile={page.profile_name or 'unrecorded'}",
        f"authenticated={str(bool(page.authenticated)).lower()}",
        f"observed_at_basis={page.observed_at_basis}",
    ]
    if page.notes:
        parts.append(f"note={page.notes}")
    return "; ".join(parts)


def _append_note(row: dict[str, Any], text: str) -> None:
    existing = row.get("evidence_notes")
    row["evidence_notes"] = text if not existing else f"{existing}; {text}"


def _find_existing_observation(conn: Any, content_sha256: str) -> dict[str, str] | None:
    """The earliest observation already holding this exact payload hash."""
    rows = conn.execute(
        "SELECT observation_id, source_record_id FROM raw_observations "
        "WHERE content_sha256 = ? ORDER BY observed_at LIMIT 1",
        [content_sha256],
    ).fetchall()
    if not rows:
        return None
    observation_id = str(rows[0][0])
    source_record_id = None if rows[0][1] is None else str(rows[0][1])
    # A non-listing observation is its own record id; reporting that back
    # as a listing_id would invent an identity the page never had.
    if source_record_id == observation_id:
        source_record_id = None
    return {"observation_id": observation_id, "source_record_id": source_record_id}


def _insert_observation(
    conn: Any,
    *,
    observation_id: str,
    capture_id: str,
    row: dict[str, Any],
    page: HitlPage,
    observed_at: datetime,
    canonical_url: str | None,
    artifact: Any,
    source_record_id: str,
) -> None:
    """Write the raw_observations row (steps 5, 8 and 10 evidence)."""
    columns = artifact.observation_columns()
    conn.execute(
        "INSERT INTO raw_observations (observation_id, capture_id, "
        "source_record_id, source_record_type, requested_url, final_url, "
        "canonical_url, observed_at, http_status, content_sha256, raw_json, "
        "raw_html_path, visible_text_path, screenshot_path) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            observation_id,
            capture_id,
            source_record_id,
            row.get("source_record_type"),
            row.get("requested_url") or page.url,
            row.get("final_url") or page.url,
            canonical_url,
            observed_at,
            page.http_status,
            columns["content_sha256"],
            row.get("raw_json"),
            columns["raw_html_path"],
            columns["visible_text_path"],
            columns["screenshot_path"],
        ],
    )


def _insert_listing_rows(
    conn: Any, row: dict[str, Any], listing_key: str, observed_at: datetime
) -> list[str]:
    """Write resale_listings and listing_snapshots from one intake row.

    Column mapping comes from the intake importer (to_models) so the
    human path and the CSV path cannot drift apart. resale_listings is
    the slowly changing identity row and is inserted once; the snapshot
    is the point-in-time fact for this observation.
    """
    pair = to_models([row])[0]
    listing = dict(pair["resale_listing"])
    snapshot = dict(pair["listing_snapshot"])
    listing["listing_id"] = listing_key
    snapshot["listing_id"] = listing_key
    snapshot["observed_at"] = observed_at

    flags: list[str] = []
    existing = conn.execute(
        "SELECT 1 FROM listing_snapshots WHERE source = ? AND listing_id = ? "
        "AND observed_at = ?",
        [snapshot.get("source"), listing_key, observed_at],
    ).fetchall()
    if existing:
        flags.append("snapshot_exists_for_observed_at")

    _insert_dict(conn, "resale_listings", listing)
    _insert_dict(conn, "listing_snapshots", snapshot)
    return flags


def _insert_dict(conn: Any, table: str, payload: dict[str, Any]) -> None:
    """Insert one coerced dict, leaving an existing key untouched."""
    coerced = {name: _coerce(name, value) for name, value in payload.items()}
    columns = list(coerced)
    placeholders = ", ".join("?" for _ in columns)
    conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) "
        "ON CONFLICT DO NOTHING",
        [coerced[name] for name in columns],
    )


def _coerce(column: str, value: Any) -> Any:
    """Coerce an intake string into the column's DuckDB type."""
    if value is None:
        return None
    if column in _TIMESTAMP_COLUMNS:
        return _parse_iso(value)
    if column in _DECIMAL_COLUMNS:
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None
    if column in _COUNT_COLUMNS:
        try:
            return int(str(value))
        except ValueError:
            return None
    return value


def _sidecar_metadata(path: Path) -> dict[str, Any]:
    """Read handover metadata a browser or extension saved beside a page.

    Two shapes are understood: a plain .url file (a bare URL, or a
    Windows shortcut with a URL= line) and a .json file carrying any of
    url, observed_at, http_status, profile_name, authenticated, notes.
    Unparseable sidecars are ignored rather than guessed at.
    """
    for candidate in (
        Path(str(path) + ".json"),
        path.with_suffix(".json"),
        Path(str(path) + ".url"),
        path.with_suffix(".url"),
    ):
        if not candidate.is_file():
            continue
        text = candidate.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            continue
        if candidate.suffix.lower() == ".json":
            found = _parse_sidecar_json(text)
            if found:
                return found
            continue
        for line in text.splitlines():
            line = line.strip()
            if line.lower().startswith("url="):
                line = line[4:].strip()
            if line.lower().startswith(("http://", "https://")):
                return {"url": line}
    return {}


def _parse_sidecar_json(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    found: dict[str, Any] = {}
    for key in ("url", "final_url", "requested_url", "canonical_url"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            found["url"] = value.strip()
            break
    observed_at = _parse_iso(data.get("observed_at"))
    if observed_at is not None:
        found["observed_at"] = observed_at
    status = data.get("http_status")
    if isinstance(status, bool):
        status = None
    if isinstance(status, (int, str)):
        try:
            found["http_status"] = int(status)
        except ValueError:
            pass
    for key in ("profile_name", "notes"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            found[key] = value.strip()
    if isinstance(data.get("authenticated"), bool):
        found["authenticated"] = data["authenticated"]
    return found


def _lookup_url(url_map: dict[str, str] | None, path: Path) -> str | None:
    if not url_map:
        return None
    for key in (str(path), path.name, path.stem):
        value = url_map.get(key)
        if value:
            return value
    return None


_TARGET_FIELDS = (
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
    "last_status",
    "notes",
)


def _normalize_target(item: Any, source: str | None) -> dict[str, Any]:
    """One queue row as a worklist entry, with a plain why added.

    The queue row's own fields are passed through untouched so a caller
    can close the row it came from; only url, source and why are filled
    in when the row does not carry them.
    """
    if isinstance(item, dict):
        target = dict(item)
    elif isinstance(item, (tuple, list)):
        padded = list(item) + [None] * (3 - len(item))
        target = {"url": padded[0], "why": padded[1], "last_success_at": padded[2]}
    else:
        target = {
            name: getattr(item, name)
            for name in _TARGET_FIELDS
            if getattr(item, name, None) is not None
        }
        for name in ("why", "priority_reason", "reason"):
            value = getattr(item, name, None)
            if value is not None:
                target.setdefault("why", value)

    url = target.get("url") or target.get("requested_url") or target.get("target_url")
    target["url"] = url
    if target.get("queue_id") is not None:
        target["queue_id"] = str(target["queue_id"])
    target["source"] = target.get("source") or source or infer_source(url)
    target["last_success_at"] = target.get("last_success_at")
    why = target.get("why") or target.get("priority_reason") or target.get("reason")
    target["why"] = why or _explain_target(target)
    return target


def _explain_target(target: dict[str, Any]) -> str:
    """Why this URL is next, in words a human can act on."""
    parts: list[str] = []
    last_success = target.get("last_success_at")
    if last_success is None:
        parts.append("never captured")
    else:
        parts.append(f"last captured {_stamp(last_success)}")
        due = target.get("next_eligible_at")
        if due is not None:
            parts.append(f"refresh due since {_stamp(due)}")
    attempts = target.get("attempts") or 0
    if target.get("state") == "failed" and attempts:
        reason = target.get("last_status") or "previous attempt failed"
        parts.append(f"retry after {attempts} attempt(s): {reason}")
    kind = target.get("url_kind")
    if kind:
        parts.append(f"{kind} page")
    priority = target.get("priority")
    if priority is not None:
        try:
            parts.append(f"priority {float(priority):g}")
        except (TypeError, ValueError):
            pass
    return "; ".join(parts) if parts else "queued for capture"


def _stamp(value: Any) -> str:
    if isinstance(value, datetime):
        return _as_utc(value).strftime("%Y-%m-%d %H:%M UTC")
    return str(value)
