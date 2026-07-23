"""Capture core implementing the Collection Standard sheet.

This package implements the mandatory capture controls from the
Collection Standard sheet (spec/collection_standard.json, 18 steps):

- scope_gate: step 1 (Scope gate, default deny).
- envelope: run envelope recorded in capture_runs (steps 1 and 2).
- browser: deterministic Playwright capture (steps 2, 3, 4, 5, 6, 7).
- artifacts: atomic artifact bundle with SHA-256 hashes (step 8).
- rate_limit: per-domain serialization, Retry-After and bounded
  retries (steps 12 and 13).

Only core dependencies are imported at module import time. Playwright
is an optional extra and is imported lazily inside fmi.capture.browser.
"""

from fmi.capture.artifacts import ArtifactBundle, ArtifactError, ArtifactResult
from fmi.capture.envelope import CaptureRunRecord, EnvelopeError, new_run
from fmi.capture.rate_limit import DomainRateLimiter, StopRoute
from fmi.capture.scope_gate import ScopeError, classify_url

__all__ = [
    "ArtifactBundle",
    "ArtifactError",
    "ArtifactResult",
    "CaptureRunRecord",
    "DomainRateLimiter",
    "EnvelopeError",
    "ScopeError",
    "StopRoute",
    "classify_url",
    "new_run",
]
