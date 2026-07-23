"""LangGraph routing for the 14-step research workflow.

Implements the stage routing of the LLM + Exa sheet. The graph has one node
per workflow step, named exactly after the sheet's stage strings, wired in
sheet order. Step 8 ("Decide on web research") is the conditional branch:
when the local corpus lacks the needed evidence the graph runs steps 9
through 11 (build Exa searches, fetch and normalize evidence, reconcile
claims); otherwise it skips straight to step 12 ("Compose answer").

The Architecture sheet's guardrail applies here: the agent never executes
unrestricted SQL or arbitrary network calls. SQL passes through
fmi.agent.sql_policy and web research only runs through the persisted Exa
manifest.

langgraph is an optional extra; STAGES and AgentState are importable
without it, and build_graph raises ImportError with an install hint when it
is missing.
"""

from __future__ import annotations

from typing import Any, Callable, TypedDict

from fmi import spec as fmi_spec

STAGES: list[str] = [step["stage"] for step in fmi_spec.llm_workflow_steps()]

DECIDE_STAGE = "Decide on web research"
COMPOSE_STAGE = "Compose answer"


class AgentState(TypedDict, total=False):
    """Shared state passed between workflow nodes.

    Keys mirror the persisted outputs of the sheet's steps: intent (1),
    resolved (2), plan (3), sql (4), policy_report (5), rows (6),
    local_evidence (7), research_needed and gaps (8), manifest (9),
    documents and evidence_spans (10), reconciliations (11), answer (12),
    trace (13) and evaluation (14).
    """

    question: str
    intent: Any
    resolved: Any
    plan: Any
    sql: str
    policy_report: Any
    rows: Any
    local_evidence: Any
    research_needed: bool
    gaps: Any
    manifest: Any
    documents: Any
    evidence_spans: Any
    reconciliations: Any
    answer: Any
    trace: Any
    evaluation: Any


def _default_decide(state: AgentState) -> dict:
    """Default step 8 node: research only when gaps were detected."""
    return {"research_needed": bool(state.get("gaps"))}


def _passthrough(state: AgentState) -> dict:
    return {}


def _default_nodes() -> dict[str, Callable[[AgentState], dict]]:
    nodes: dict[str, Callable[[AgentState], dict]] = {
        stage: _passthrough for stage in STAGES
    }
    nodes[DECIDE_STAGE] = _default_decide
    return nodes


def _route_research(state: AgentState) -> str:
    return "research" if state.get("research_needed") else "skip"


def build_graph(
    nodes: dict[str, Callable[[AgentState], dict]] | None = None,
    checkpointer: Any | None = None,
) -> Any:
    """Build and compile the 14-node LangGraph StateGraph.

    nodes maps stage names to implementations; stages without an override
    use passthrough defaults so the topology is testable in isolation. The
    checkpointer is optional and passed straight to compile.
    """
    try:
        from langgraph.graph import END, START, StateGraph
    except ImportError as err:
        raise ImportError(
            "langgraph is required to build the agent graph; install the "
            "'agent' extra: uv sync --extra agent"
        ) from err

    implementations = _default_nodes()
    if nodes:
        unknown = sorted(set(nodes) - set(STAGES))
        if unknown:
            raise ValueError(
                f"unknown stage names: {unknown}; valid stages come from "
                "fmi.spec.llm_workflow_steps()"
            )
        implementations.update(nodes)

    graph = StateGraph(AgentState)
    for stage in STAGES:
        graph.add_node(stage, implementations[stage])

    graph.add_edge(START, STAGES[0])

    decide_index = STAGES.index(DECIDE_STAGE)
    compose_index = STAGES.index(COMPOSE_STAGE)

    # Linear edges in sheet order up to the decision node (steps 1 to 8).
    for i in range(decide_index):
        graph.add_edge(STAGES[i], STAGES[i + 1])

    # Step 8 decides whether the Exa branch (steps 9 to 11) runs.
    graph.add_conditional_edges(
        DECIDE_STAGE,
        _route_research,
        {
            "research": STAGES[decide_index + 1],
            "skip": STAGES[compose_index],
        },
    )

    # Research branch stays in sheet order and rejoins at step 12.
    for i in range(decide_index + 1, compose_index):
        graph.add_edge(STAGES[i], STAGES[i + 1])

    # Steps 12 to 14 run linearly, then the workflow ends.
    for i in range(compose_index, len(STAGES) - 1):
        graph.add_edge(STAGES[i], STAGES[i + 1])
    graph.add_edge(STAGES[-1], END)

    return graph.compile(checkpointer=checkpointer)
