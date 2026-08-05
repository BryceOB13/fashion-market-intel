"""Command registration tests for fmi.cli.

Pins the mid-file __main__ guard regression: `python -m fmi.cli` executes
the guard at its position in the file, so every @app.command defined
below it was invisible to exactly that invocation. grailed-harvest -- the
incident-path command -- was defined after the guard and did not exist
under `python -m fmi.cli`.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

from fmi.cli import app


def test_grailed_harvest_is_registered():
    names = {command.name for command in app.registered_commands}
    assert "grailed-harvest" in names


def test_main_guard_is_last_statement():
    # Import-time registration (the test above) cannot catch the bug:
    # under import the guard is False and registration always completes.
    # The structural invariant that actually matters is positional.
    source = Path(sys.modules["fmi.cli"].__file__).read_text()
    tree = ast.parse(source)
    guards = [
        node
        for node in tree.body
        if isinstance(node, ast.If)
        and any(
            isinstance(name, ast.Name) and name.id == "__name__"
            for name in ast.walk(node.test)
        )
    ]
    assert len(guards) == 1, "fmi.cli must have exactly one __main__ guard"
    assert tree.body[-1] is guards[0], (
        "the __main__ guard must be the last statement in fmi.cli; a "
        "mid-file guard hides every command defined after it from "
        "`python -m fmi.cli`"
    )


def test_python_dash_m_sees_grailed_harvest():
    # The end-to-end check: the module executed as __main__, exactly the
    # invocation the incident runbooks use.
    result = subprocess.run(
        [sys.executable, "-m", "fmi.cli", "--help"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "grailed-harvest" in result.stdout
