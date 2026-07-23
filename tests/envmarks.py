"""Skip markers for tests that read local data assets.

The Reddit-discourse rollup DB (FMI_TRENDS_DB) is built locally by the
streetwear-trend-detector package and cannot ride a fresh clone.
CI does not have it; a test that needs it must say so and stand aside --
the same contract test_capture_browser already keeps for its browser.
A skip is visible in every run summary; a hidden deselect is not.
"""
from __future__ import annotations

import pytest

from fmi import mcp_server as _MCP

# Resolved exactly as the server resolves it, so the skip and the code
# can never disagree about which file matters.
TRENDS_DB = _MCP._trends_db_path()

requires_local_corpus = pytest.mark.skipif(
    not TRENDS_DB.is_file(),
    reason="needs the local trends rollup DB (FMI_TRENDS_DB); absent on "
           "fresh clones and CI runners",
)
