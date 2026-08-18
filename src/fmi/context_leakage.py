"""A generic denylist scanner.

    WHAT IT IS FOR

A shared engine should not carry vocabulary that belongs to one
deployment (internal project names, identifiers, customer terms). This
module scans a tree for a denylist of patterns and reports the hits per
rule and per file, so "the tree is clean" is a number that can be
re-measured rather than a claim.

    WHY IT SCANS A NAMED TREE

"The repository is clean" is ambiguous: the working checkout and a
committed ref are different trees, and they can differ by orders of
magnitude (untracked or uncommitted material exists in one and not the
other). `scan()` therefore takes the tree it is scanning as an argument
and the report names it.

    WHERE THE DENYLIST COMES FROM

The denylist belongs to the workspace being protected, not to this
code. `load_denylist()` reads it from a JSON file (path argument, or the
FMI_PRIVATE_DENYLIST environment variable):

    [{"rule": "project-code", "pattern": "\\\\bPRJ-\\\\d{4}\\\\b",
      "what": "an internal project code", "ignore_case": false}, ...]

`EXAMPLE_DENYLIST` below is a placeholder for an invented workspace. It
exists so the scanner has a documented default and a test subject; it
names nothing real.

The patterns are deliberately literal. A clever regex that matched the
intent would also match the fix, and then the scanner stops being able
to tell.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

Rule = tuple[str, re.Pattern[str], str]

#     (rule, pattern, what it is) -- an INVENTED workspace.
EXAMPLE_DENYLIST: tuple[Rule, ...] = (
    ("project-code", re.compile(r"\bPRJ-\d{4}\b"),
     "an internal project code"),
    ("customer-name", re.compile(r"\bAcme Widgets\b", re.I),
     "a customer name"),
    ("codename", re.compile(r"\bcodename bluebird\b", re.I),
     "an internal codename"),
)

ASSET_SUFFIXES = (".svg", ".png", ".pdf", ".jpg", ".jpeg", ".ttf")
EXAMPLE_ASSET_MARKER = re.compile(r"PRJ-\d{4}|acme-widgets", re.I)

DENYLIST_ENV = "FMI_PRIVATE_DENYLIST"


@dataclass(frozen=True)
class Leak:
    rule: str
    path: str
    count: int
    what: str


def load_denylist(path: str | os.PathLike[str] | None = None
                  ) -> tuple[Rule, ...]:
    """Read a workspace denylist from JSON.

    `path=None` reads FMI_PRIVATE_DENYLIST; when that is unset too, the
    placeholder `EXAMPLE_DENYLIST` is returned. A malformed entry raises
    rather than being skipped: a rule that silently fails to load is a
    category nobody is checking.
    """
    source = path or os.environ.get(DENYLIST_ENV)
    if not source:
        return EXAMPLE_DENYLIST
    raw = json.loads(Path(source).read_text())
    rules: list[Rule] = []
    for entry in raw:
        flags = re.I if entry.get("ignore_case") else 0
        rules.append((entry["rule"], re.compile(entry["pattern"], flags),
                      entry.get("what", entry["rule"])))
    if not rules:
        raise ValueError(f"denylist {source} defines no rules")
    return tuple(rules)


def _git(args: list[str], root: Path, *, text: bool = True):
    return subprocess.run(["git", *args], capture_output=True, text=text,
                          cwd=root).stdout


def _tracked(ref: str | None, root: Path) -> list[str]:
    if ref is None:
        out = _git(["ls-files"], root)
    else:
        out = _git(["ls-tree", "-r", ref, "--name-only"], root)
    return [f for f in out.split("\n") if f.strip()]


def _read(path: str, ref: str | None, root: Path) -> str:
    if ref is None:
        try:
            return (root / path).read_text(errors="ignore")
        except Exception:
            return ""
    # BYTES, then decode with errors ignored. A tracked binary that is
    # not in ASSET_SUFFIXES must not crash the scan on one undecodable
    # byte: a scanner that dies partway through reports a smaller number
    # than the truth -- the worst failure mode available to it.
    out = _git(["show", f"{ref}:{path}"], root, text=False)
    return out.decode("utf-8", errors="ignore")


def scan(ref: str | None = None, *,
         denylist: tuple[Rule, ...] | None = None,
         asset_marker: re.Pattern[str] | None = None,
         root: str | os.PathLike[str] = ".",
         ) -> tuple[list[Leak], list[str]]:
    """(text hits, flagged asset files) for one tree.

    `ref=None` scans the tracked files of the working checkout at
    `root`; a git ref scans that committed tree, which is how a pushed
    branch gets audited separately from local work in progress.
    Asset files are matched by NAME against `asset_marker`, never read.
    """
    rules = load_denylist() if denylist is None else denylist
    marker = EXAMPLE_ASSET_MARKER if asset_marker is None else asset_marker
    base = Path(root)
    leaks: list[Leak] = []
    assets: list[str] = []
    for path in _tracked(ref, base):
        if path.lower().endswith(ASSET_SUFFIXES):
            if marker.search(path):
                assets.append(path)
            continue
        text = _read(path, ref, base)
        if not text:
            continue
        for rule, rx, what in rules:
            n = len(rx.findall(text))
            if n:
                leaks.append(Leak(rule, path, n, what))
    return leaks, assets


def report(ref: str | None = None, **kwargs) -> str:
    leaks, assets = scan(ref, **kwargs)
    tree = "working checkout" if ref is None else f"tree `{ref}`"
    by_rule: Counter[str] = Counter()
    by_file: Counter[str] = Counter()
    for lk in leaks:
        by_rule[lk.rule] += lk.count
        by_file[lk.path] += lk.count
    total = sum(by_rule.values())
    lines = [f"DENYLIST SCAN — {tree}", ""]
    if not total and not assets:
        lines.append("  clean: no denylisted content found")
        return "\n".join(lines)
    lines.append(f"  {total:,} hits across {len(by_file)} files, "
                 f"{len(assets)} flagged assets")
    lines.append("")
    for rule, n in by_rule.most_common():
        lines.append(f"   {n:6,}  {rule}")
    lines.append("")
    lines.append("  WORST FILES")
    for path, n in by_file.most_common(12):
        lines.append(f"   {n:5}  {path}")
    return "\n".join(lines)


def clean(ref: str | None = None, **kwargs) -> bool:
    leaks, assets = scan(ref, **kwargs)
    return not leaks and not assets


__all__ = ["EXAMPLE_DENYLIST", "DENYLIST_ENV", "Leak", "load_denylist",
           "scan", "report", "clean"]
