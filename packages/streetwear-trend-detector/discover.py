#!/usr/bin/env python3
"""Discovery layer: surface trends that do not have a name yet.

The lexicon can only find what it already names. This pipeline embeds post
text, clusters it, computes each cluster's growth/diffusion metrics in
DuckDB, filters to candidates that are small + accelerating + coherent +
NOT already covered by the lexicon, and names them: heuristically from
c-TF-IDF terms, plus a naming prompt via the Claude API when credentials
resolve (zero-arg client; falls back silently to heuristic names).

Usage:
  uv run python discover.py [--months 6] [--max-docs 120000] [--no-llm]

Outputs data/discovery/candidates.json and prints a table. Runs on whatever
subset months exist locally; more history = better acceleration estimates.
"""
import argparse
import json
import os
import re
import sys

import numpy as np
import pandas as pd

import pipeline as pl

P2_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "one_line": {"type": "string"},
        "category": {"type": "string", "enum": [
            "footwear", "denim", "outerwear", "aesthetic", "accessory",
            "silhouette", "technique", "other"]},
        "rooted_in": {"type": "string"},
        "novelty": {"type": "string", "enum": [
            "named-mainstream", "named-niche", "unnamed-emerging"]},
        "confidence": {"type": "number"},
    },
    "required": ["name", "one_line", "category", "rooted_in", "novelty",
                 "confidence"],
    "additionalProperties": False,
}

P2_SYSTEM = (
    "You name an emerging fashion micro-trend from a cluster of related "
    "posts. Use the simplest name an insider would use. Base everything "
    "only on the posts. Output JSON only."
)


def load_posts(con, months, max_docs):
    """Recent window of posts from core + maker subs, deduped, with month."""
    core = ",".join(f"'{s}'" for s in set(pl.SUBREDDITS) | set(pl.SIGNAL_GROUPS))
    df = con.sql(f"""
        WITH recent AS (SELECT DISTINCT mo FROM submissions ORDER BY mo DESC LIMIT {months})
        SELECT txt, sub, mo FROM submissions
        WHERE sub IN ({core}) AND mo IN (SELECT mo FROM recent)
          AND length(txt) BETWEEN 20 AND 2000
          AND txt NOT LIKE '%[removed]%' AND txt NOT LIKE '%[deleted]%'
          AND txt NOT LIKE '%removed by moderator%'
          AND txt NOT LIKE '%image processing%'
          AND txt NOT LIKE '%automod%' AND txt NOT LIKE '%your submission%'
          AND txt NOT LIKE '%rule %' AND txt NOT LIKE '%upvote%'
          AND txt NOT LIKE '%questions thread%' AND txt NOT LIKE '%daily thread%'
          AND txt NOT LIKE '%weekly thread%' AND txt NOT LIKE '%megathread%'
          AND txt NOT LIKE '%simple questions%'
    """).df()
    df = df.drop_duplicates(subset="txt")
    if len(df) > max_docs:
        df = df.sample(max_docs, random_state=0)
    df["doc"] = df.txt.str.slice(0, 300)
    return df.reset_index(drop=True)


def embed(docs):
    """Embed with an on-disk cache keyed by the doc list content."""
    import hashlib
    key = hashlib.sha256("\x00".join(docs).encode()).hexdigest()[:16]
    cache = os.path.join(pl.CACHE_DIR, f"emb_{key}.npy")
    if os.path.exists(cache):
        print("(embeddings from cache)", flush=True)
        return np.load(cache)
    from sentence_transformers import SentenceTransformer
    import torch
    device = "mps" if torch.backends.mps.is_available() else "cpu"
    model = SentenceTransformer("all-MiniLM-L6-v2", device=device)
    vecs = model.encode(docs, batch_size=256, normalize_embeddings=True,
                        show_progress_bar=True)
    np.save(cache, vecs)
    return vecs


def cluster(vecs, min_cluster_size):
    """HDBSCAN scales badly with dimensionality; SVD to 64 dims first turns
    an hour on 100k x 384 into a couple of minutes. leaf selection +
    low min_samples yields many small clusters (micro-trends) instead of
    a few giant blobs; re-normalizing the reduced vectors keeps euclidean
    distance close to cosine."""
    from sklearn.cluster import HDBSCAN
    from sklearn.decomposition import TruncatedSVD
    reduced = TruncatedSVD(n_components=64, random_state=0).fit_transform(vecs)
    reduced /= np.linalg.norm(reduced, axis=1, keepdims=True)
    h = HDBSCAN(min_cluster_size=min_cluster_size, min_samples=5,
                cluster_selection_method="leaf", metric="euclidean",
                n_jobs=-1, copy=True)
    return h.fit_predict(reduced)


def top_terms(df, n_terms=8):
    """c-TF-IDF style: terms distinctive to each cluster."""
    from sklearn.feature_extraction.text import CountVectorizer
    grouped = df.groupby("cluster")["doc"].apply(" ".join)
    if grouped.empty:
        return {}
    cv = CountVectorizer(stop_words="english", ngram_range=(1, 2),
                         min_df=1, max_features=60000)
    X = np.asarray(cv.fit_transform(grouped).todense(), dtype=float)
    tf = X / X.sum(axis=1, keepdims=True)
    idf = np.log(1 + X.shape[0] / (1 + (X > 0).sum(axis=0)))
    scores = tf * idf
    vocab = np.array(cv.get_feature_names_out())
    return {
        cid: [t for t in vocab[np.argsort(scores[i])[::-1][:n_terms * 2]]
              if not t.isdigit()][:n_terms]
        for i, cid in enumerate(grouped.index)
    }


def lexicon_covered(sample_docs):
    """True if the cluster is already tracked by the lexicon."""
    pats = [d["pat"] for d in pl.LEXICON.values()]
    hits = sum(1 for doc in sample_docs
               if any(re.search(p, doc) for p in pats))
    return hits / max(len(sample_docs), 1) > 0.5


def llm_name(sample_posts, months_active, distinct_subs):
    """P2 naming via Claude; returns None on any failure (offline, no creds)."""
    try:
        import anthropic
        client = anthropic.Anthropic()
        resp = client.messages.create(
            model="claude-opus-4-8",
            max_tokens=1024,
            system=P2_SYSTEM,
            thinking={"type": "adaptive"},
            output_config={"effort": "low",
                           "format": {"type": "json_schema", "schema": P2_SCHEMA}},
            messages=[{"role": "user", "content": json.dumps({
                "sample_posts": sample_posts[:20],
                "months_active": months_active,
                "distinct_subreddits": distinct_subs,
            })}],
        )
        if resp.stop_reason == "refusal" or not resp.content:
            return None
        text = next(b.text for b in resp.content if b.type == "text")
        return json.loads(text)
    except Exception as e:
        print(f"  (llm naming unavailable: {str(e)[:80]})", flush=True)
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", type=int, default=6)
    ap.add_argument("--max-docs", type=int, default=40_000)
    ap.add_argument("--min-cluster", type=int, default=25)
    ap.add_argument("--no-llm", action="store_true")
    args = ap.parse_args()

    con = pl.connect()
    pl.subset_view(con, "submissions")
    df = load_posts(con, args.months, args.max_docs)
    print(f"{len(df):,} posts across {df.mo.nunique()} months", flush=True)
    if len(df) < 5000:
        sys.exit("not enough local data yet; let the seeder run longer")

    vecs = embed(df.doc.tolist())
    df["cluster"] = cluster(vecs, args.min_cluster)
    n_clusters = df.cluster.max() + 1
    noise = (df.cluster == -1).mean()
    print(f"{n_clusters} clusters ({noise:.0%} noise)", flush=True)

    # per-cluster metrics in DuckDB
    con.register("clustered", df[["cluster", "sub", "mo", "doc"]])
    m = con.sql("""
        WITH tot AS (SELECT mo, count(*) n_tot FROM clustered GROUP BY 1),
        cm AS (
          SELECT cluster, mo, count(*) n, count(DISTINCT sub) n_subs
          FROM clustered WHERE cluster >= 0 GROUP BY 1, 2
        )
        SELECT c.cluster,
               sum(c.n) AS total,
               count(DISTINCT c.mo) AS months_active,
               max(c.n_subs) AS peak_subs,
               regr_slope(10000.0 * c.n / t.n_tot, epoch(c.mo) / 2629800)
                 AS rate_slope,
               avg(10000.0 * c.n / t.n_tot) AS avg_rate
        FROM cm c JOIN tot t USING (mo)
        GROUP BY 1
    """).df()

    # coherence: mean similarity to cluster centroid
    coh = {}
    for cid in range(n_clusters):
        idx = np.flatnonzero(df.cluster.values == cid)
        if len(idx) > 2000:
            idx = np.random.default_rng(0).choice(idx, 2000, replace=False)
        v = vecs[idx]
        coh[cid] = float((v @ v.mean(axis=0)).mean())
    m["coherence"] = m.cluster.map(coh)

    # candidates: small + accelerating + coherent + multi-sub + not lexicon-known
    share = m.total / m.total.sum()
    cand = m[(share < 0.03) & (m.rate_slope > 0) & (m.coherence > 0.45)
             & (m.peak_subs >= 2) & (m.months_active >= 2)]
    cand = cand.sort_values("rate_slope", ascending=False).head(15)

    terms = top_terms(df[df.cluster.isin(cand.cluster)])
    out = []
    for _, row in cand.iterrows():
        cid = int(row.cluster)
        sample = (df[df.cluster == cid].doc
                  .drop_duplicates().head(20).tolist())
        if lexicon_covered(sample):
            continue
        entry = {
            "cluster": cid,
            "heuristic_name": " / ".join(terms.get(cid, [])[:3]),
            "top_terms": terms.get(cid, []),
            "total_posts": int(row.total),
            "months_active": int(row.months_active),
            "peak_subs": int(row.peak_subs),
            "rate_slope": round(float(row.rate_slope), 3),
            "coherence": round(float(row.coherence), 3),
            "sample_posts": sample[:5],
        }
        if not args.no_llm:
            named = llm_name(sample, int(row.months_active), int(row.peak_subs))
            if named:
                entry["p2"] = named
        out.append(entry)

    os.makedirs(os.path.join(pl.BASE_DIR, "data", "discovery"), exist_ok=True)
    path = os.path.join(pl.BASE_DIR, "data", "discovery", "candidates.json")
    json.dump(out, open(path, "w"), indent=2)
    print(f"\n{len(out)} unnamed candidates -> {path}\n", flush=True)
    for e in out:
        name = e.get("p2", {}).get("name") or e["heuristic_name"]
        nov = e.get("p2", {}).get("novelty", "?")
        print(f"  [{e['cluster']:>3}] {name}  ({e['total_posts']} posts, "
              f"slope {e['rate_slope']}, {nov})")


if __name__ == "__main__":
    main()
