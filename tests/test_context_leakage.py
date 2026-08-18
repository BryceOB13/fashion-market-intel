"""The denylist scanner, proved on a planted synthetic tree.

Every test builds a throwaway git repository under tmp_path and plants
content matching the placeholder denylist (an invented workspace), so
the scanner is exercised end to end on invented terms only.

The last test is the ratchet a real workspace runs: point
FMI_PRIVATE_DENYLIST at that workspace's own denylist file and the
generic engine under src/ must contain none of it.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess

import pytest

from fmi import context_leakage as CL

REPO = pathlib.Path(__file__).resolve().parents[1]


def _git(root: pathlib.Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True)


@pytest.fixture()
def planted(tmp_path):
    """A repo with one clean file, two files with planted terms, a
    flagged asset and a tracked binary -- all committed."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "engine.py").write_text("def capture():\n    return 1\n")
    (root / "billing.py").write_text(
        'CODES = ["PRJ-1001", "PRJ-1002"]\n'
        'CUSTOMER = "Acme Widgets"\n')
    (root / "notes.md").write_text("Roadmap: codename bluebird.\n")
    (root / "PRJ-1001-diagram.svg").write_text("<svg/>")
    (root / "blob.bin").write_bytes(b"\x00\xf7\xff PRJ-9009 \xf7")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "plant")
    return root


def test_planted_terms_are_found_per_rule_and_per_file(planted):
    leaks, assets = CL.scan(None, root=planted)
    by = {(lk.path, lk.rule): lk.count for lk in leaks}
    assert by[("billing.py", "project-code")] == 2
    assert by[("billing.py", "customer-name")] == 1
    assert by[("notes.md", "codename")] == 1
    assert not any(lk.path == "engine.py" for lk in leaks)
    assert assets == ["PRJ-1001-diagram.svg"]
    assert not CL.clean(None, root=planted)


def test_the_scanner_survives_a_tracked_binary(planted):
    """One undecodable byte must not end the scan: a scanner that dies
    partway through reports a smaller number than the truth. Both the
    working-tree path and the git-ref path read the binary."""
    for ref in (None, "HEAD"):
        leaks, _assets = CL.scan(ref, root=planted)
        assert any(lk.path == "blob.bin" for lk in leaks), ref
        assert any(lk.path == "billing.py" for lk in leaks), ref


def test_the_working_tree_and_a_ref_are_different_trees(planted):
    """Removing a leak from the checkout does not remove it from the
    commit, and the report says which tree it read."""
    (planted / "notes.md").write_text("Roadmap: to be decided.\n")
    working, _ = CL.scan(None, root=planted)
    committed, _ = CL.scan("HEAD", root=planted)
    assert not any(lk.path == "notes.md" for lk in working)
    assert any(lk.path == "notes.md" for lk in committed)
    assert "working checkout" in CL.report(None, root=planted)
    assert "tree `HEAD`" in CL.report("HEAD", root=planted)


def test_a_clean_tree_reports_clean(tmp_path):
    root = tmp_path / "clean"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "engine.py").write_text("x = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "clean")
    assert CL.clean(None, root=root)
    assert "clean: no denylisted content found" in CL.report(
        None, root=root)


def test_a_workspace_denylist_loads_from_json(tmp_path, planted, monkeypatch):
    """The denylist belongs to the workspace, not to the code."""
    path = tmp_path / "denylist.json"
    path.write_text(json.dumps([
        {"rule": "function-name", "pattern": r"\bcapture\b",
         "what": "a planted term"},
        {"rule": "any-case", "pattern": "CODES", "ignore_case": True},
    ]))
    rules = CL.load_denylist(path)
    assert [r for r, _rx, _w in rules] == ["function-name", "any-case"]
    leaks, _ = CL.scan(None, root=planted, denylist=rules)
    assert {(lk.path, lk.rule) for lk in leaks} == {
        ("engine.py", "function-name"), ("billing.py", "any-case")}

    monkeypatch.setenv(CL.DENYLIST_ENV, str(path))
    assert [r for r, _rx, _w in CL.load_denylist()] == [
        "function-name", "any-case"]
    monkeypatch.delenv(CL.DENYLIST_ENV)
    assert CL.load_denylist() is CL.EXAMPLE_DENYLIST


def test_an_empty_or_malformed_denylist_is_refused(tmp_path):
    """A rule that silently fails to load is a category nobody checks."""
    empty = tmp_path / "empty.json"
    empty.write_text("[]")
    with pytest.raises(ValueError):
        CL.load_denylist(empty)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([{"rule": "x"}]))
    with pytest.raises(KeyError):
        CL.load_denylist(bad)


@pytest.mark.skipif(
    not os.environ.get(CL.DENYLIST_ENV),
    reason=f"{CL.DENYLIST_ENV} is not set; the operator's private denylist "
           "lives outside this repository",
)
def test_the_generic_engine_stays_free_of_the_operator_denylist():
    """The ratchet a real workspace runs against this checkout."""
    leaks, _assets = CL.scan(None, root=REPO, asset_marker=re.compile(r"$^"))
    inside = {lk.path: lk.count for lk in leaks if lk.path.startswith("src/")}
    assert not inside, f"denylisted terms found under src/: {inside}"
