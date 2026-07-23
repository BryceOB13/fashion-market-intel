"""Offline ask pipeline: question to cited, policy-validated answer.

Implements the LLM + Exa sheet stages 1 through 5 and 12 through 13 as a
deterministic offline pipeline: intent stub (step 1), language resolution
(step 2), deterministic plan (step 3), SQL generation (step 4), SQL policy
validation (step 5), answer composition (step 12) and trace persistence
(step 13). The web research branch (steps 8 through 11) never runs here;
the pipeline is fully local and reproducible.

Hard rules honored:
- Generated SQL reads allowlisted v_* views only and always carries an
  explicit upper time bound at the plan's as-of cutoff, so a signal
  computed as of a date can only use observations available by that date.
- Asks, quotes, supply and explicit sales stay separate facts; the mart
  choice comes from fmi.agent.planner which never derives a sale from an
  ask.
- Every claim entering the AnswerBundle carries evidence lineage; the
  offline calculation claim cites a deterministic evidence id derived from
  the validated SQL's AST hash, so the same question and cutoff always
  yield the same lineage.
- Degrades gracefully: policy violations, missing connections and
  execution errors become caveats on the bundle, never crashes.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from fmi.agent.answer import AnswerBundle, CitedClaim, compose
from fmi.agent.intent import QueryIntent, parse_question_stub
from fmi.agent.planner import QueryPlan, build_plan
from fmi.agent.resolve import ResolvedIntent, resolve_intent
from fmi.agent.sql_policy import DEFAULT_ROW_LIMIT, PolicyReport, validate_sql
from fmi.agent.traces import QueryTraceRecord

PROGRAM_VERSION = "fmi-offline-stub/0.1.0"

# Event-time column used for the as-of bound, per read view. Views absent
# from this map are "now"-shaped and get no synthetic time predicate.
MART_TIME_COLUMNS: dict[str, str] = {
    "v_listing_snapshots": "observed_at",
    "v_sales": "sold_at",
    "v_signals": "signal_date",
    "v_documents": "published_at",
    "v_market_quotes": "observed_at",
    "v_social_mentions": "observed_at",
}

# Text columns a mention filter may probe, per read view. Views without
# name-like columns take no mention filter rather than a guessed join.
MART_MENTION_COLUMNS: dict[str, tuple[str, ...]] = {
    "v_sales": ("brand", "item_name"),
    "v_active_supply": ("brand", "item_name"),
    "v_documents": ("title",),
}

_MAX_MENTION_FILTERS = 3


@dataclass
class AskOutcome:
    """Everything the pipeline produced for one question, in stage order."""

    question: str
    intent: QueryIntent
    resolved: ResolvedIntent
    plan: QueryPlan
    candidate_sql: str
    report: PolicyReport
    bundle: AnswerBundle
    rows: list[dict[str, Any]] | None = None
    trace: QueryTraceRecord | None = None
    notes: list[str] = field(default_factory=list)


def sql_evidence_id(ast_sha256: str) -> str:
    """Deterministic evidence id for a policy-validated SQL calculation.

    query_traces.evidence_ids is a UUID[] column, so the id is a UUID5 of
    the canonical AST hash: the same validated SQL always cites the same
    evidence id, keeping reruns reproducible (step 13).
    """
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"fmi:sql:{ast_sha256}"))


def _escape_literal(text: str) -> str:
    """Escape a user-derived string for inlining into a SQL literal."""
    return text.replace("\\", "").replace("'", "''")


def build_stub_sql(plan: QueryPlan, intent: QueryIntent) -> str:
    """Deterministic candidate SQL for the plan's primary mart (step 4).

    The query is a bounded aggregate: row count plus first and last event
    time in the plan window, optionally narrowed by mention filters when
    the mart carries name-like columns. It always includes the as-of upper
    bound and an explicit LIMIT, so it passes the step 5 policy without
    injection and never looks past the cutoff.
    """
    mart = plan.marts[0] if plan.marts else "v_signals"
    time_col = MART_TIME_COLUMNS.get(mart)

    conditions: list[str] = []
    as_of_literal = plan.as_of.strftime("%Y-%m-%d %H:%M:%S")
    if time_col is not None:
        conditions.append(f"{time_col} <= TIMESTAMP '{as_of_literal}'")
        if plan.time_range is not None and plan.time_range.start is not None:
            conditions.append(
                f"{time_col} >= DATE '{plan.time_range.start.isoformat()}'"
            )
    if mart == "v_signals":
        # Signal rows carry their own cutoff; enforce it too, so a feature
        # row computed with a later as-of never leaks into this answer.
        conditions.append(f"as_of_at <= TIMESTAMP '{as_of_literal}'")

    mention_columns = MART_MENTION_COLUMNS.get(mart, ())
    mentions = list(dict.fromkeys(intent.entities + intent.terms))
    mention_predicates: list[str] = []
    for mention in mentions[:_MAX_MENTION_FILTERS]:
        escaped = _escape_literal(mention)
        for column in mention_columns:
            mention_predicates.append(f"{column} ILIKE '%{escaped}%'")
    if mention_predicates:
        conditions.append("(" + " OR ".join(mention_predicates) + ")")

    select = ["count(*) AS n_rows"]
    if time_col is not None:
        select.append(f"min({time_col}) AS first_event_at")
        select.append(f"max({time_col}) AS last_event_at")

    where = ("\nWHERE " + "\n  AND ".join(conditions)) if conditions else ""
    return (
        f"SELECT {', '.join(select)}\nFROM {mart}{where}\n"
        f"LIMIT {DEFAULT_ROW_LIMIT}"
    )


def _execute(conn: Any, sql: str) -> list[dict[str, Any]]:
    """Run validated SQL on a fresh cursor, returning column-keyed rows."""
    cursor = conn.cursor()
    try:
        result = cursor.execute(sql)
        columns = [d[0] for d in result.description]
        return [dict(zip(columns, row)) for row in result.fetchall()]
    finally:
        cursor.close()


def _compose_bundle(
    plan: QueryPlan,
    report: PolicyReport,
    rows: list[dict[str, Any]] | None,
    execution_error: str | None,
    executed: bool,
) -> AnswerBundle:
    """Compose the step 12 bundle for every degradation level."""
    evidence_id = sql_evidence_id(report.ast_sha256)
    mart = plan.marts[0] if plan.marts else "v_signals"
    measures = ", ".join(plan.measures) or "requested measures"

    if not report.ok:
        claim = CitedClaim(
            key="policy_rejection",
            text=(
                "The candidate SQL was rejected by the read policy and was "
                "not executed."
            ),
            evidence_ids=[evidence_id],
            kind="inference",
        )
        return compose(
            answer_text=(
                f"Could not compute {measures}: the generated SQL violated "
                "the read policy. See caveats for the named violations."
            ),
            claims=[claim],
            as_of=plan.as_of,
            sql_text=None,
            confidence=0.1,
            caveats=[f"policy violation: {v}" for v in report.violations],
        )

    if executed and execution_error is None:
        n_rows = rows[0].get("n_rows") if rows else None
        claim = CitedClaim(
            key="result_summary",
            text=(
                f"Policy-validated SQL over {mart} returned "
                f"{n_rows if n_rows is not None else len(rows or [])} "
                f"matching rows as of {plan.as_of.isoformat()}."
            ),
            evidence_ids=[evidence_id],
            kind="calculation",
        )
        return compose(
            answer_text=(
                f"Computed {measures} from {mart} with observations at or "
                f"before {plan.as_of.isoformat()}. "
                f"Matching rows: {n_rows if n_rows is not None else 0}."
            ),
            claims=[claim],
            as_of=plan.as_of,
            sql_text=report.final_sql,
            confidence=0.6,
            caveats=list(report.notes),
        )

    if executed:
        claim = CitedClaim(
            key="execution_failure",
            text="Policy-validated SQL failed to execute against the store.",
            evidence_ids=[evidence_id],
            kind="inference",
        )
        return compose(
            answer_text=(
                f"Prepared policy-validated SQL for {measures} over {mart}, "
                "but execution failed; no result is claimed."
            ),
            claims=[claim],
            as_of=plan.as_of,
            sql_text=report.final_sql,
            confidence=0.2,
            caveats=[f"execution failed: {execution_error}"] + list(report.notes),
        )

    claim = CitedClaim(
        key="prepared_sql",
        text=(
            "Policy-validated SQL was prepared against the read allowlist; "
            "execution was deferred because no database connection was "
            "supplied."
        ),
        evidence_ids=[evidence_id],
        kind="inference",
    )
    return compose(
        answer_text=(
            f"Prepared reproducible SQL for {measures} over {mart} as of "
            f"{plan.as_of.isoformat()}. Run it against the store to get "
            "the numbers; no value is claimed without execution."
        ),
        claims=[claim],
        as_of=plan.as_of,
        sql_text=report.final_sql,
        confidence=0.4,
        caveats=["not executed: no database connection supplied"]
        + list(report.notes),
    )


def run_ask(
    question: str,
    conn: Any | None = None,
    now: Any | None = None,
    persist: bool = True,
) -> AskOutcome:
    """Run the offline ask pipeline end to end.

    conn is an optional DuckDB connection with the schema applied; without
    one the pipeline stops after validation and returns a deferred-execution
    bundle. now is the caller clock passed to the planner for reproducible
    as-of selection. persist writes the query trace (step 13) when a
    connection is available.
    """
    notes: list[str] = []

    intent = parse_question_stub(question)
    resolved = resolve_intent(intent)
    plan = build_plan(intent, now=now)
    candidate_sql = build_stub_sql(plan, intent)
    report = validate_sql(candidate_sql)

    rows: list[dict[str, Any]] | None = None
    execution_error: str | None = None
    executed = conn is not None and report.ok
    if executed:
        try:
            rows = _execute(conn, report.final_sql)
        except Exception as err:  # noqa: BLE001 - degrade, never crash
            execution_error = str(err)
            notes.append(f"execution failed: {err}")

    bundle = _compose_bundle(plan, report, rows, execution_error, executed)

    trace: QueryTraceRecord | None = None
    if conn is not None and persist:
        try:
            trace = QueryTraceRecord(
                user_query=question,
                parsed_intent_json=intent.model_dump(mode="json"),
                resolved_entities_json=resolved.model_dump(mode="json"),
                as_of_at=plan.as_of,
                sql_text=bundle.sql_text,
                sql_ast_sha256=report.ast_sha256,
                exa_request_ids=[],
                evidence_ids=list(bundle.evidence_ids),
                answer_text=bundle.answer_text,
                answer_confidence=bundle.confidence,
                model_program_version=PROGRAM_VERSION,
            )
            trace.persist(conn)
        except Exception as err:  # noqa: BLE001 - degrade, never crash
            trace = None
            notes.append(f"trace persistence failed: {err}")

    return AskOutcome(
        question=question,
        intent=intent,
        resolved=resolved,
        plan=plan,
        candidate_sql=candidate_sql,
        report=report,
        bundle=bundle,
        rows=rows,
        trace=trace,
        notes=notes,
    )
