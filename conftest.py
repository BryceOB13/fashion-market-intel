"""Ensure src/ is importable even when the editable .pth is skipped.

In a cloud-synced checkout on macOS the .venv contents can acquire the
UF_HIDDEN flag, and CPython 3.13 silently skips hidden .pth files,
which breaks the editable install. If imports of fmi ever fail under uv run,
the durable fix is:  chflags -R nohidden .venv
"""

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
