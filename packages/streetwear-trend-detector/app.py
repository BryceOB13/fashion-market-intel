"""Interactive trend experimentation tool (Streamlit) over the local subset.

Thin view over pipeline.py: change subreddits, dates, entities, and
thresholds; watch the trend explorer and watchlist update. Every query's
wall time is printed to keep the DuckDB efficiency story visible.

Run: uv run streamlit run app.py
"""
import os
import time

import pandas as pd
import streamlit as st

import pipeline as pl

st.set_page_config(page_title="Streetwear Trend Radar", layout="wide")


@st.cache_resource
def get_con():
    con = pl.connect()
    pl.subset_view(con, "submissions")
    if os.path.isdir(os.path.join(pl.SUBSET_DIR, "comments")):
        pl.subset_view(con, "comments")
    return con


con = get_con()

st.sidebar.title("Trend Radar")
kind = st.sidebar.radio("Source", ["submissions", "comments"],
                        help="submissions cover 2023-12 onward; comments 2005-2021")
subs = st.sidebar.multiselect("Subreddits", pl.SUBREDDITS, default=pl.SUBREDDITS)
entities = st.sidebar.multiselect("Entities", sorted(pl.LEXICON),
                                  default=sorted(pl.LEXICON))
min_n = st.sidebar.slider("Watchlist: min monthly mentions", 1, 100, 10)
max_n = st.sidebar.slider("Watchlist: mainstream volume cap", 100, 10000, 2000)

subs_sql = ",".join(f"'{s}'" for s in subs)


@st.cache_data(ttl=600)
def load_mentions(kind, subs_key, ents_key):
    t = time.time()
    con.execute(f"CREATE OR REPLACE VIEW active AS SELECT * FROM {kind} WHERE sub IN ({subs_sql})")
    pl.mentions(con, "active", entities=list(ents_key))
    f = pl.features(con)
    return f, time.time() - t


try:
    feats, secs = load_mentions(kind, tuple(subs), tuple(entities))
except Exception as e:
    st.error(f"No local subset for '{kind}' yet. Run build_subset.py. ({e})")
    st.stop()

st.caption(f"mentions + features rebuilt in {secs:.2f}s (DuckDB, local subset)")

tab_advise, tab_explore, tab_watch, tab_maker, tab_region, tab_sql = st.tabs(
    ["Advisor", "Trend Explorer", "Watchlist", "Maker Signal", "Regions",
     "SQL Console"])

with tab_advise:
    st.subheader("Collection advisor")
    st.caption("Describe your collection direction; get back the cuts, "
               "treatments, colors, and techniques the data supports, with "
               "the metrics cited.")
    brief = st.text_area(
        "Collection direction",
        placeholder=("e.g. spring drop, workwear-leaning heavyweight basics, "
                     "denim-forward, mid-price, earth-tone palette, "
                     "targeting 18-30 streetwear buyers"),
        height=120)
    if st.button("Advise", type="primary") and brief.strip():
        import advisor
        try:
            with st.spinner("Reading the market..."):
                st.markdown(advisor.advise(brief))
        except Exception as e:
            if "authentication" in str(e).lower() or "api_key" in str(e).lower():
                st.error(
                    "The advisor needs an Anthropic API key. Set it once and "
                    "restart the app:\n\n"
                    "    export ANTHROPIC_API_KEY=sk-ant-...\n\n"
                    "Create one at console.anthropic.com. Everything else in "
                    "this app works without it.")
            else:
                st.error(str(e)[:300])

with tab_explore:
    ent = st.selectbox("Entity", sorted(feats.entity.unique()))
    s = feats[feats.entity == ent].set_index("mo").sort_index()
    s["rate (3mo avg)"] = s["rate"].rolling(3, min_periods=1).mean()
    c1, c2 = st.columns(2)
    c1.line_chart(s[["rate", "rate (3mo avg)"]], height=260)
    c1.caption("mentions per 10k subset posts, raw and smoothed")
    c2.line_chart(s[["n_subs"]], height=260)
    c2.caption("distinct subreddits (diffusion)")

    # Deep history from the standing database, when built
    db_path = os.path.join(pl.BASE_DIR, "trends.duckdb")
    if os.path.exists(db_path):
        try:
            hcon = pl.connect(db_path=db_path, read_only=True)
            hist = hcon.sql(f"""
                WITH tot AS (SELECT mo, sum(n) AS t FROM mentions_comments GROUP BY 1)
                SELECT m.mo, 10000.0 * m.n / tot.t AS rate
                FROM mentions_comments m JOIN tot USING (mo)
                WHERE m.entity = '{ent}' ORDER BY m.mo""").df()
            hcon.close()
            if len(hist) > 3:
                hist["rate (3mo avg)"] = hist["rate"].rolling(3, min_periods=1).mean()
                st.line_chart(hist.set_index("mo")[["rate (3mo avg)"]], height=220)
                st.caption("deep history: comments era (2013-2021 as seeded)")
        except Exception:
            pass

    # What this entity moves with (month-over-month change correlation)
    if "corr_cache" not in st.session_state:
        try:
            st.session_state.corr_cache = pl.correlations(con)
        except Exception:
            st.session_state.corr_cache = None
    cc = st.session_state.corr_cache
    if cc is not None and len(cc):
        mine = cc[(cc.a == ent) | (cc.b == ent)].copy()
        if len(mine):
            mine["with"] = mine.apply(
                lambda r: r.b if r.a == ent else r.a, axis=1)
            mine["leads"] = mine.apply(
                lambda r: (f"{ent} leads by {abs(r.best_lag)}mo" if
                           ((r.best_lag > 0) == (r.a == ent)) and r.best_lag != 0
                           else (f"follows by {abs(r.best_lag)}mo"
                                 if r.best_lag != 0 else "coincident")), axis=1)
            st.dataframe(
                mine.sort_values("corr", key=abs, ascending=False)
                    [["with", "corr", "leads", "months"]].head(10),
                use_container_width=True)
            st.caption("co-movement: correlation of month-over-month changes")
    gt_path = os.path.join(pl.CACHE_DIR, "gtrends", ent.replace(" ", "_") + ".parquet")
    if os.path.exists(gt_path):
        gt = pd.read_parquet(gt_path)
        if len(gt):
            st.line_chart(gt.set_index("date")[["search_interest"]], height=200)
            st.caption("Google Trends search interest (mainstream label)")
    st.dataframe(s.reset_index()[["mo", "n", "n_authors", "n_subs", "rate",
                                  "d1", "accel", "z_trailing"]].tail(24),
                 use_container_width=True)

with tab_watch:
    wl = pl.watchlist(con, min_n=min_n, max_n=max_n)
    st.dataframe(wl, use_container_width=True)
    st.caption("high early signal, still below the mainstream volume band")

with tab_maker:
    st.caption("Supply-side and market signals, each kept out of the core detector: "
               "founder subs show what brand owners bet on, production subs show "
               "technique adoption by print/sew shops, resale subs show what actually "
               "sells secondhand.")
    t = time.time()
    pl.maker_mentions(con, kind)
    grp = st.radio("Signal group", ["founder", "production", "resale"], horizontal=True)
    tiers_pick = st.multiselect("Tiers", ["technique", "blank", "product", "silhouette",
                                          "denim", "color", "footwear-type", "aesthetic"],
                                default=["technique", "blank"])
    tier_sql = ",".join(f"'{x}'" for x in tiers_pick) or "''"
    mix = con.sql(f"""
        SELECT strftime(mo, '%Y-%m') AS month, entity, 100 * sum(share_of_grp) AS pct
        FROM maker_mentions WHERE grp = '{grp}' AND tier IN ({tier_sql})
        GROUP BY 1, 2 ORDER BY 1
    """).df()
    st.caption(f"{time.time()-t:.2f}s")
    if len(mix):
        keep = mix.groupby("entity")["pct"].sum().nlargest(10).index
        st.line_chart(mix[mix.entity.isin(keep)]
                      .pivot(index="month", columns="entity", values="pct").fillna(0),
                      height=320)
        st.caption(f"{grp} mindshare: % of that scene's lexicon mentions per month")
    st.dataframe(pl.maker_lead(con, grp=grp), use_container_width=True)
    st.caption("lead_months > 0 means this scene was on it before the consumer subs")

with tab_region:
    st.caption("Reddit has no geo fields; regions come from region-specific fashion "
               "subs plus Google Trends by country. Regional subs are excluded from "
               "the core series so their false positives never pollute the detector.")
    t = time.time()
    pl.regional_mentions(con, kind)
    ent_r = st.selectbox("Entity ", sorted(pl.LEXICON), key="region_entity")
    rm = con.sql(f"""
        SELECT strftime(mo, '%Y-%m') AS month, region, sum(n) AS n
        FROM regional_mentions WHERE entity = '{ent_r}'
        GROUP BY 1, 2 ORDER BY 1
    """).df()
    st.caption(f"{time.time()-t:.2f}s")
    if len(rm):
        st.line_chart(rm.pivot(index="month", columns="region", values="n").fillna(0),
                      height=300)
        fs = pl.region_first_seen(con)
        st.dataframe(fs[fs.entity == ent_r], use_container_width=True)
        st.caption("months_vs_core < 0 means that region discussed it before the core subs")
    snap = os.path.join(pl.CACHE_DIR, "gtrends_regions",
                        ent_r.replace(" ", "_") + "__country.parquet")
    if os.path.exists(snap):
        d = pd.read_parquet(snap).nlargest(15, "interest")
        st.bar_chart(d.set_index("country")["interest"], height=280)
        st.caption("Google Trends: search interest by country (full timeframe)")

with tab_sql:
    q = st.text_area("DuckDB SQL over views 'submissions'/'comments' and tables "
                     "'mentions'/'feats'", "SELECT * FROM feats ORDER BY mo DESC LIMIT 20")
    if st.button("Run"):
        t = time.time()
        try:
            st.dataframe(con.sql(q).df(), use_container_width=True)
            st.caption(f"{time.time()-t:.3f}s")
        except Exception as e:
            st.error(str(e))
