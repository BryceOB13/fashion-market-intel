"""Tests for fmi.agent.graph (LLM + Exa sheet stage routing).

STAGES must be importable without langgraph and equal the 14 stage names
from fmi.spec.llm_workflow_steps(). build_graph loads langgraph lazily and
wires the conditional Exa branch: step 8 gates steps 9 through 11.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from fmi import spec as fmi_spec
from fmi.agent.graph import COMPOSE_STAGE, DECIDE_STAGE, STAGES

SRC = Path(__file__).resolve().parents[1] / "src"


def test_stages_are_the_14_spec_stage_names():
    expected = [step["stage"] for step in fmi_spec.llm_workflow_steps()]
    assert STAGES == expected
    assert len(STAGES) == 14


def test_decide_and_compose_stages_sit_at_steps_8_and_12():
    assert STAGES.index(DECIDE_STAGE) == 7
    assert STAGES.index(COMPOSE_STAGE) == 11


def test_stages_import_without_langgraph():
    # A fresh interpreter with langgraph imports blocked must still be able
    # to import STAGES; the graph dependency is strictly lazy.
    code = (
        "import sys\n"
        "import importlib.abc\n"
        "class Blocker(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'langgraph' or fullname.startswith('langgraph.'):\n"
        "            raise ImportError('langgraph is blocked in this test')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Blocker())\n"
        "from fmi.agent.graph import STAGES\n"
        "assert len(STAGES) == 14\n"
        "print('stages-ok')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "stages-ok" in result.stdout


def test_build_graph_has_one_node_per_stage():
    pytest.importorskip("langgraph")
    from fmi.agent.graph import build_graph

    compiled = build_graph()
    node_names = set(compiled.get_graph().nodes)
    assert set(STAGES) <= node_names


def test_unknown_stage_override_rejected():
    pytest.importorskip("langgraph")
    from fmi.agent.graph import build_graph

    with pytest.raises(ValueError, match="unknown stage"):
        build_graph(nodes={"Not a stage": lambda state: {}})


def _tracking_overrides(visited):
    """Node overrides that record execution order and keep step 8's logic."""

    def _mark(stage):
        def node(state):
            visited.append(stage)
            return {}

        return node

    overrides = {stage: _mark(stage) for stage in STAGES}

    def deciding(state):
        visited.append(DECIDE_STAGE)
        return {"research_needed": bool(state.get("gaps"))}

    overrides[DECIDE_STAGE] = deciding
    return overrides


def test_exa_branch_runs_when_gaps_exist():
    pytest.importorskip("langgraph")
    from fmi.agent.graph import build_graph

    visited: list[str] = []
    compiled = build_graph(nodes=_tracking_overrides(visited))
    compiled.invoke({"question": "q", "gaps": ["missing contemporaneous evidence"]})
    assert visited == STAGES  # full sheet order, steps 9 to 11 included


def test_exa_branch_skipped_without_gaps():
    pytest.importorskip("langgraph")
    from fmi.agent.graph import build_graph

    visited: list[str] = []
    compiled = build_graph(nodes=_tracking_overrides(visited))
    compiled.invoke({"question": "q", "gaps": []})
    assert visited == STAGES[:8] + STAGES[11:]
    assert "Build Exa searches" not in visited
    assert "Fetch and normalize evidence" not in visited
    assert "Reconcile claims" not in visited
    assert COMPOSE_STAGE in visited
