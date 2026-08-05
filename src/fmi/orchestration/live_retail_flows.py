"""Prefect flow for the live brand-direct retail capture.

    WHY A SEPARATE FLOW MODULE

prefect_flows.py is the Grailed engine: it plans Algolia partitions, holds
a watermark per index, and replans a manifest when partitions drift past
the pagination ceiling. None of that applies to a storefront JSON endpoint
that publishes a whole catalog in pages of 250 and keeps no cursor. Sharing
a module would mean sharing constants that mean different things in each,
which is how two schedules quietly start enforcing one policy.

What IS shared is the failure DISCIPLINE that prefect_flows.py enforces,
because a run that captured nothing must never finish green:

  1. One brand failing must not kill the run. The Grailed daily isolates
     each partition so one oversized partition cannot abort the day; the
     same isolation lives one level down here, in
     fetch_brand, which converts any per-shop exception into a recorded
     result -- so this flow inherits it by construction rather than by
     copying a try/except.
  2. A degraded-but-green run is invisible to a state-change automation, so
     losing more than WATCHDOG_FAILURE_RATIO of the planned brands logs the
     literal ``WATCHDOG:`` token at ERROR. External alerting matches that
     token instead of parsing sentence structure that drifts on rewording.
  3. A fully failed run must RAISE, so Prefect shows Failed rather than
     Completed. The raise happens LAST, after the capture run has been
     closed and the report assembled, so it costs the green checkmark and
     nothing else.

The tokens and the ratio are imported from prefect_flows rather than
re-declared, so an operator who retunes the alerting threshold retunes it
once and both engines move together.

    SCHEDULE

Daily at 08:00 UTC. Deliberately after the 06:00 Grailed incremental and
before the 07:30 nightly export would be too tight -- 08:00 leaves the
export reading a settled corpus and keeps the two capture engines off the
same database endpoint at the same minute. The deployment block is not in
prefect.yaml; it is written out in docs/LIVE_RETAIL.md.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any

# Same reasoning as prefect_flows.py: a remote runner loads this file BY
# PATH out of a fresh clone, where only the file's own directory is on
# sys.path and PYTHONPATH is already fixed by the time the deployment's
# environment applies. Deriving src/ from __file__ works regardless of cwd.
_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from fmi.orchestration.prefect_flows import (
    WATCHDOG_FAILURE_RATIO,
    WATCHDOG_TOKEN,
    NothingCapturedError,
)

try:
    from prefect import flow, get_run_logger

    PREFECT_AVAILABLE = True
except ImportError:  # Importable without the orchestration extra, as elsewhere.
    PREFECT_AVAILABLE = False

    def _identity_decorator(fn=None, **_kwargs):
        if fn is not None:
            return fn
        return lambda decorated: decorated

    flow = _identity_decorator

    def get_run_logger():
        return logging.getLogger(__name__)


LIVE_RETAIL_DAILY_CRON = "0 8 * * *"

# The catalogs measured on 2026-08-05 top out at the endpoint's 250/page cap
# with most brands at exactly one full page; 4 pages covers 1,000 products
# per brand, which no brand on the roster currently approaches. Raising it
# costs one request per brand per extra page and nothing else.
DEFAULT_MAX_PAGES = 4


def _load_harvest():
    """Import the harvest engine, which lives in scripts/, not in the package.

    scripts/ is not part of the hatchling wheel (packages = ["src/fmi"]), so
    on a Prefect runner that ran `pip install --no-deps .` there is no
    `scripts` package to import. What DOES exist there is the clone the
    deployment's git_clone step made, and this file is loaded by path out of
    it -- so the engine is reachable as a sibling directory of src/.

    Both routes are tried and neither is silent: if the module cannot be
    found the error names every path that was searched, because a harvest
    that cannot be located must not be mistaken for a harvest that found
    nothing to do.
    """
    try:
        from scripts import live_retail_harvest  # type: ignore

        return live_retail_harvest
    except ImportError:
        pass

    searched = []
    for root in (_SRC.parent, Path.cwd()):
        candidate = root / "scripts" / "live_retail_harvest.py"
        searched.append(str(candidate))
        if not candidate.is_file():
            continue
        spec = importlib.util.spec_from_file_location(
            "fmi_live_retail_harvest", candidate
        )
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        # Registered before exec so the module's own imports resolve if it
        # ever grows a self-reference.
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    raise ModuleNotFoundError(
        "live_retail_harvest not importable as `scripts.live_retail_harvest` "
        f"and not found at any of: {searched}. The Prefect deployment must "
        "pull the whole repository (prefect.yaml's git_clone step does), not "
        "just the installed package -- scripts/ is outside the wheel."
    )


@flow(name="live-retail-daily")
def live_retail_daily(
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    delay: float = 1.0,
    workers: int = 4,
    brands: str = "",
    raw_dir: str | None = None,
    db_path: str = ":memory:",
) -> dict[str, Any]:
    """Walk every live brand's storefront endpoint and merge the result.

    Returns the harvest report. Raises NothingCapturedError when no brand
    was captured, so the flow run lands Failed instead of green.

    Failure surfacing, mirroring the Grailed daily:

    - Per brand: an unreachable or blocked shop is recorded and the walk
      continues. A 403 or a surviving 429 STOPS that brand for the run and
      is never retried around.
    - Flow end: losing more than WATCHDOG_FAILURE_RATIO of the planned
      brands logs ``WATCHDOG:`` at ERROR. Capturing ZERO brands raises.

    The same Prefect Cloud automation that watches the Grailed deployments
    covers this one: scope the "Flow run state entering Failed or Crashed"
    trigger to this deployment as well.
    """
    log = get_run_logger()
    harvest_module = _load_harvest()

    kwargs: dict[str, Any] = {
        "max_pages": max_pages,
        "delay": delay,
        "workers": workers,
        "slugs": brands.split(",") if brands else None,
        "db_path": db_path,
    }
    if raw_dir:
        kwargs["raw_dir"] = Path(raw_dir)

    # No try/except around the harvest itself. Per-brand isolation already
    # lives inside it; anything that escapes is a defect in the run as a
    # whole (no DATABASE_URL, an empty roster, a dead Neon endpoint at open
    # time) and must surface as a Failed flow run, not be flattened into a
    # report that reads like a quiet day.
    report = harvest_module.harvest(**kwargs)

    planned = int(report.get("brands_planned") or 0)
    captured = int(report.get("brands_ok") or 0)
    blocked = list(report.get("brands_blocked") or ())
    failed = list(report.get("brands_failed") or ())
    lost = len(blocked) + len(failed)

    coverage = report.get("coverage_overall") or {}
    log.info(
        "live-retail run %s: %d/%d brands, %d products, %d documents merged; "
        "composition %.1f%%, made-in %.1f%%, marked down %.1f%%",
        report.get("run_id"),
        captured,
        planned,
        report.get("products_fetched") or 0,
        (report.get("merge_counts") or {}).get("records_seen") or 0,
        float(coverage.get("composition_pct") or 0.0),
        float(coverage.get("made_in_pct") or 0.0),
        float(coverage.get("marked_down_pct") or 0.0),
    )

    # A shop that changed the currency it publishes in would otherwise put
    # a re-based price series into the corpus without a word. The harvest
    # records the live value over the roster's; this makes it loud.
    drift = report.get("currency_drift") or {}
    if drift:
        log.error("%s currency drift detected: %s", WATCHDOG_TOKEN, drift)

    if report.get("merge_error"):
        log.error(
            "%s run %s fetched %d products but the merge failed: %s",
            WATCHDOG_TOKEN,
            report.get("run_id"),
            report.get("products_fetched") or 0,
            report["merge_error"],
        )

    # Order matters, exactly as in prefect_flows._enforce_run_outcome: the
    # WATCHDOG line must land BEFORE the raise, because the raise ends the
    # run and a log-matching automation should see the token on either path.
    if planned > 0 and lost > WATCHDOG_FAILURE_RATIO * planned:
        log.error(
            "%s run %s lost %d of %d planned brands (blocked: %s; failed: %s)",
            WATCHDOG_TOKEN,
            report.get("run_id"),
            lost,
            planned,
            blocked or "none",
            [f["slug"] for f in failed] or "none",
        )

    if planned > 0 and captured == 0:
        raise NothingCapturedError(
            f"run {report.get('run_id')}: 0 of {planned} live brands captured; "
            "raising so the flow run lands Failed instead of green"
        )

    return report


__all__ = [
    "DEFAULT_MAX_PAGES",
    "LIVE_RETAIL_DAILY_CRON",
    "live_retail_daily",
]
