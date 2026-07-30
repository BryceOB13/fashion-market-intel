#!/usr/bin/env python3
"""Vocabulary scout: never stop learning new terms to query.

Mines the archive itself for RISING n-grams the lexicon does not cover yet:
compares each 2-3 word phrase's rate in the most recent months against the
period before, keeps fashion-anchored phrases that are accelerating, and
excludes anything the lexicon already matches. Complements the editorial
web harvest (see VOCAB_SOURCES.md) and the embedding discovery layer.

Runs in refresh.sh and the finalize chain. Output:
  data/discovery/rising_terms.json  plus a printed shortlist.
Promotion stays a human/LLM decision: add winners to pipeline.LEXICON.
"""
import json
import os
import re

import numpy as np
import pandas as pd

import pipeline as pl

RECENT_MONTHS = 4
SAMPLE = 60_000
MIN_RECENT_RATE = 5.0     # per 100k docs
MIN_GROWTH = 2.0

ANCHORS = (
    "jean|denim|pant|trouser|short|skirt|dress|jacket|coat|hoodie|crewneck|"
    "sweater|knit|cardigan|shirt|tee|top|blazer|suit|vest|fleece|"
    "shoe|boot|sneaker|loafer|heel|sandal|mule|sole|"
    "fit|cut|leg|silhouette|hem|collar|sleeve|waist|rise|"
    "wash|dye|print|embroider|stitch|fabric|cotton|wool|leather|suede|nylon|"
    "linen|mesh|canvas|cord|terry|fur|"
    "core$|core |aesthetic|style|wear$"
)
JUNK = re.compile(
    r"amazon|http|www|reddit|thread|questions|removed|deleted|moderator|"
    r"upvote|subreddit|dm me|size|sizing|shipping|refund|seller|link|"
    r"anyone|does any|looking for|help me|where can|what do|check out|"
    r"discord|feedback|concept|instagram|follow|giveaway|drop live|"
    r"presale|pre order|kickstarter")


# Trend language lives in discussion subs; replica-QC and marketplace subs
# drown it in grading boilerplate ("fit tts", "midsole color"), so they are
# excluded from vocabulary mining (they stay in the detector itself).
MINE_SUBS = [
    "streetwear", "malefashionadvice", "femalefashionadvice",
    "frugalmalefashion", "japanesestreetwear", "techwearclothing",
    "rawdenim", "sneakers", "streetwearstartup", "clothingstartups",
    "vintagefashion", "thriftstorehauls",
]


def docs_for(con, lo_off, hi_off):
    """Sampled docs for months in (max_mo - hi_off, max_mo - lo_off]."""
    subs = ",".join(f"'{s}'" for s in MINE_SUBS)
    # NB: USING SAMPLE runs BEFORE a same-level WHERE in DuckDB, so the
    # filter must live in a subquery or the sample is taken from all rows.
    return con.sql(f"""
        SELECT txt FROM (
          WITH mx AS (SELECT max(mo) m FROM submissions)
          SELECT txt FROM submissions, mx
          WHERE mo > mx.m - INTERVAL {hi_off} MONTH
            AND mo <= mx.m - INTERVAL {lo_off} MONTH
            AND sub IN ({subs})
            AND length(txt) BETWEEN 20 AND 1500
        ) USING SAMPLE reservoir({SAMPLE} ROWS) REPEATABLE (42)
    """).df().txt.tolist()


def rates(docs, vocab=None):
    from sklearn.feature_extraction.text import CountVectorizer
    cv = CountVectorizer(ngram_range=(2, 3), min_df=10, max_features=200_000,
                         stop_words="english", vocabulary=vocab, binary=True)
    X = cv.fit_transform(docs) if vocab is None else cv.transform(docs)
    counts = np.asarray(X.sum(axis=0)).ravel()
    return cv.get_feature_names_out(), 100_000.0 * counts / max(len(docs), 1)


def lexicon_covers(term):
    for d in pl.LEXICON.values():
        if re.search(d["pat"], term):
            return True
        for pre in d["pre"]:
            frag = pre.strip("%").replace("%", " ")
            if frag and frag in term:
                return True
    return False


def main():
    con = pl.connect(db_path=os.path.join(pl.BASE_DIR, "trends.duckdb"),
                     read_only=True) if os.path.exists(
        os.path.join(pl.BASE_DIR, "trends.duckdb")) else None
    if con is None:
        con = pl.connect()
        pl.subset_view(con, "submissions")
    recent = docs_for(con, 0, RECENT_MONTHS)
    # same months one year earlier, so seasonality cannot masquerade as growth
    prior = docs_for(con, 12, 12 + RECENT_MONTHS)
    print(f"{len(recent):,} recent docs vs {len(prior):,} prior", flush=True)

    terms, r_rate = rates(recent)
    _, p_rate = rates(prior, vocab={t: i for i, t in enumerate(terms)})
    anchor = re.compile(ANCHORS)
    rows = []
    for t, rr, pr in zip(terms, r_rate, p_rate):
        if rr < MIN_RECENT_RATE:
            continue
        growth = rr / max(pr, 1.0)
        if growth < MIN_GROWTH:
            continue
        if JUNK.search(t) or not anchor.search(t):
            continue
        if lexicon_covers(t):
            continue
        rows.append({"term": t, "recent_per_100k": round(float(rr), 1),
                     "prior_per_100k": round(float(pr), 1),
                     "growth": round(float(growth), 1)})
    rows.sort(key=lambda r: r["growth"] * r["recent_per_100k"], reverse=True)
    # collapse n-gram families: drop a term that contains or is contained by
    # an already-kept stronger term
    kept = []
    for r in rows:
        if any(r["term"] in k["term"] or k["term"] in r["term"] for k in kept):
            continue
        kept.append(r)
    rows = kept[:40]

    out = os.path.join(pl.BASE_DIR, "data", "discovery", "rising_terms.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    json.dump(rows, open(out, "w"), indent=2)
    print(f"\n{len(rows)} rising uncovered terms -> {out}\n")
    for r in rows[:25]:
        print(f"  {r['term']:<34} {r['recent_per_100k']:>7}/100k  "
              f"x{r['growth']}")


if __name__ == "__main__":
    main()
