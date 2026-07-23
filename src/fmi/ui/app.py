"""Streamlit analyst app (Architecture sheet, "Research interface").

Signal cards, collection timelines, term diffusion curves and an evidence
panel that always shows the reproducible SQL and as-of time next to the
result (Product Model sheet: every answer is cited and reproducible).

streamlit is imported inside main so importing this module never requires
the 'service' extra. Run it with:

    uv run streamlit run src/fmi/ui/app.py

The queries reuse the same allowlisted read views and the same signals and
watchlist SQL builders as the FastAPI service, so the UI cannot read
anything the policy layer would reject.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any


def _rows(conn: Any, sql: str) -> list[dict[str, Any]]:
    cursor = conn.cursor()
    try:
        result = cursor.execute(sql)
        columns = [d[0] for d in result.description]
        return [dict(zip(columns, r)) for r in result.fetchall()]
    finally:
        cursor.close()


def main() -> None:
    """Render the analyst app. Requires the 'service' extra."""
    try:
        import streamlit as st
    except ImportError as err:  # pragma: no cover - exercised only without extra
        raise ImportError(
            "streamlit is required for the analyst UI; install the 'service' "
            "extra and run: streamlit run src/fmi/ui/app.py"
        ) from err

    from fmi.agent.sql_policy import validate_sql
    from fmi.api.main import signals_sql, watchlist_sql
    from fmi.config import settings
    from fmi.db.connection import connect

    st.set_page_config(page_title="Fashion Market Intelligence", layout="wide")
    st.title("Fashion Market Intelligence")
    st.caption(
        "Event-time signals over allowlisted read views. Every panel shows "
        "the SQL and the as-of time it ran with."
    )

    conn = connect(settings.duckdb_path, apply_schema=True)

    with st.sidebar:
        st.header("Point-in-time cutoff")
        as_of = st.date_input("As of", value=date.today())
        min_score = st.slider("Watchlist min score", 0.0, 1.0, 0.7, 0.05)
        grain = st.selectbox(
            "Signal grain",
            ["entity", "collection", "item", "silhouette", "term"],
            index=0,
        )

    def run_panel(title: str, sql: str) -> list[dict[str, Any]]:
        report = validate_sql(sql)
        st.subheader(title)
        if not report.ok:
            st.error("Query failed the read policy: " + "; ".join(report.violations))
            st.code(sql, language="sql")
            return []
        rows = _rows(conn, report.final_sql)
        with st.expander("Reproducible SQL and as-of", expanded=False):
            st.code(report.final_sql, language="sql")
            st.write({"as_of": str(as_of), "ast_sha256": report.ast_sha256})
        return rows

    tab_watch, tab_timeline, tab_terms = st.tabs(
        ["Watchlist", "Collection timeline", "Term diffusion"]
    )

    with tab_watch:
        cards = run_panel(
            "Watchlist cards", watchlist_sql(as_of, min_score, grain=grain)
        )
        if not cards:
            st.info("No breakouts or resurgences clear the threshold yet.")
        for card in cards:
            kinds = []
            if (card.get("breakout_score") or 0) >= min_score:
                kinds.append("breakout")
            if (card.get("resurgence_score") or 0) >= min_score:
                kinds.append("resurgence")
            st.metric(
                label=f"{card.get('entity_id')} ({', '.join(kinds) or 'signal'})",
                value=round(
                    max(
                        card.get("breakout_score") or 0.0,
                        card.get("resurgence_score") or 0.0,
                    ),
                    3,
                ),
            )

    with tab_timeline:
        start = as_of - timedelta(days=365)
        rows = run_panel(
            "Collection signal timeline",
            signals_sql("collection", None, None, start, as_of, 2000),
        )
        if rows:
            st.line_chart(
                {"breakout_score": [r.get("breakout_score") or 0 for r in rows]}
            )
        else:
            st.info("No collection signals in the window.")

    with tab_terms:
        start = as_of - timedelta(days=365)
        rows = run_panel(
            "Term momentum",
            signals_sql("term", None, None, start, as_of, 2000),
        )
        if rows:
            st.line_chart(
                {"term_momentum": [r.get("term_momentum") or 0 for r in rows]}
            )
        else:
            st.info("No term signals in the window.")


if __name__ == "__main__":
    main()
