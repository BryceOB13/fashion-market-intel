"""Full-system fidelity gate: spec/*.json versus the built code.

Runs scripts/fidelity_check.py main() and asserts that no check reports
a gap (a missing adapter, metric SQL template or import module shows up
as a named failing check). Individual contracts also have their own
focused tests, so a failure here always names the module or field that
drifted.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "fidelity_check.py"


def _load_checker():
    module_spec = importlib.util.spec_from_file_location("fidelity_check", _SCRIPT)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


def test_fidelity_report_shape():
    report = _load_checker().main()
    assert set(report) == {"ok", "failures", "checks"}
    names = [check["name"] for check in report["checks"]]
    assert names == [
        "ddl",
        "enums",
        "metrics",
        "intake",
        "models",
        "agent_stages",
        "adapters",
        "clients",
    ]
    for check in report["checks"]:
        assert check["ok"] == (check["details"] == [])


def test_fidelity_no_gaps():
    report = _load_checker().main()
    failing = [check for check in report["checks"] if not check["ok"]]
    message = "\n".join(
        f"{check['name']}:\n  " + "\n  ".join(check["details"])
        for check in failing
    )
    assert report["ok"], f"spec-versus-code gaps remain:\n{message}"
