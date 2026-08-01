import sys, re, json, statistics as st
sys.path.insert(0, "src")
from fmi.db.connection import connect

c = connect()

SQL = """
select listing_id, coalesce(brand,'?') br, coalesce(item_name,'') nm,
       coalesce(category,'?') cat, coalesce(size_label,'?') sz, description d
from resale_listings
where description ilike '%rise%' and description ilike '%inseam%'
  and (description ilike '%outseam%' or description ilike '%out seam%'
       or description ilike '%total length%' or description ilike '%full length%'
       or description ilike '%side length%' or description ilike '%overall length%')
"""
rows = c.execute(SQL).fetchall()
print("rows pulled:", len(rows), file=sys.stderr)

NUM = r"(\d{1,3}(?:[.,]\d{1,2})?(?:\s*[-/]\s*\d{1,2}(?:/\d{1,2})?)?)"
UNIT = r"\s*(cm|centimet\w*|in\b|inch\w*|\"|''|”|′′)?"


def tonum(s):
    s = s.strip().replace(",", ".")
    m = re.match(r"^(\d+(?:\.\d+)?)\s*[-/]\s*(\d+)(?:/(\d+))?$", s)
    if m:
        a = float(m.group(1))
        if m.group(3):                      # 12 1/2
            return a + float(m.group(2)) / float(m.group(3))
        return a                            # 12-13 range -> take low
    try:
        return float(s)
    except ValueError:
        return None


def grab(d, labels):
    """Return (value, unit_token) for the first label match, either order."""
    for lab in labels:
        for pat in (
            lab + r"[^\dA-Za-z\n]{0,14}" + NUM + UNIT,     # "front rise: 12in"
            NUM + UNIT + r"[^\dA-Za-z\n]{0,6}" + lab,      # "12in front rise"
        ):
            m = re.search(pat, d, re.I)
            if m:
                v = tonum(m.group(1))
                if v:
                    return v, (m.group(2) or "").lower()
    return None, None


CM = ("cm", "centimet")
FRONT = [r"front\s*[- ]?\s*rise", r"rise\s*\(?\s*front\s*\)?", r"f\.?\s?rise", r"前股上"]
BACK = [r"back\s*[- ]?\s*rise", r"rear\s*rise", r"rise\s*\(?\s*back\s*\)?", r"後股上"]
BARE = [r"(?<!front )(?<!back )(?<!total )rise"]
INS = [r"in\s*[- ]?\s*seam", r"inside\s*leg", r"股下"]
OUT = [r"out\s*[- ]?\s*seam", r"total\s*length", r"full\s*length", r"side\s*length",
       r"overall\s*length", r"total\s*len", r"股上下|総丈"]
WAIST = [r"waist", r"waistband\s*width", r"w\s*:"]


def isc(tok, v, kind):
    """resolve unit -> return inches, or None if unresolvable"""
    if tok and tok.startswith(CM):
        return v / 2.54
    if tok:
        return v
    return None


out = []
for lid, br, nm, cat, sz, d in rows:
    d = re.sub(r"\s+", " ", d)
    fr, fu = grab(d, FRONT)
    bk, bu = grab(d, BACK)
    ba, bau = grab(d, BARE)
    ins, iu = grab(d, INS)
    o, ou = grab(d, OUT)
    w, wu = grab(d, WAIST)
    if ins is None or o is None:
        continue
    # label used for the rise number we test
    if fr is not None:
        rise, ru, lab = fr, fu, "front"
    elif bk is not None and ba is None:
        rise, ru, lab = bk, bu, "back"
    elif ba is not None:
        rise, ru, lab = ba, bau, "bare"
    else:
        continue
    # --- unit resolution, per listing, explicit first then magnitude ---
    toks = [t for t in (ru, iu, ou) if t]
    if toks:
        unit = "cm" if any(t.startswith(CM) for t in toks) else "in"
    else:
        unit = "cm" if o > 34 else "in"          # outseam: >34 can only be cm
    k = 1 / 2.54 if unit == "cm" else 1.0
    rise, ins, o = rise * k, ins * k, o * k
    bkq = bk * k if bk is not None else None
    wq = w * k if w is not None else None
    # sanity bounds, inches
    if not (2 <= ins <= 40 and 8 <= o <= 52 and 4 <= rise <= 26):
        continue
    if o <= ins:
        continue
    drop = o - ins
    if not (5 <= drop <= 26):
        continue
    out.append(dict(lid=lid, br=br, nm=nm[:70], cat=cat, sz=sz, unit=unit, lab=lab,
                    rise=round(rise, 2), ins=round(ins, 2), out=round(o, 2),
                    drop=round(drop, 2), delta=round(rise - drop, 2),
                    back=None if bkq is None else round(bkq, 2),
                    waist=None if wq is None else round(wq, 2),
                    both=(fr is not None and bk is not None)))

print("parsed triples:", len(out), file=sys.stderr)
json.dump(out, open("data/rise.json", "w"))


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    i = (len(xs) - 1) * p
    lo, hi = int(i), min(int(i) + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (i - lo), 2)


def line(name, xs):
    if not xs:
        print(f"{name:26s} n=0"); return
    print(f"{name:26s} n={len(xs):5d}  p10 {pct(xs,.10):6.2f}  p25 {pct(xs,.25):6.2f}  "
          f"MED {pct(xs,.50):6.2f}  p75 {pct(xs,.75):6.2f}  p90 {pct(xs,.90):6.2f}  "
          f"mean {st.mean(xs):6.2f}")


print("\n=== DELTA = quoted rise - (outseam - inseam), INCHES, by label ===")
for lab in ("front", "bare", "back"):
    line(f"delta [{lab} rise]", [r["delta"] for r in out if r["lab"] == lab])

print("\n=== share behaving as back rise (delta > +2.5in) ===")
for lab in ("front", "bare", "back"):
    g = [r for r in out if r["lab"] == lab]
    if g:
        n = sum(1 for r in g if r["delta"] > 2.5)
        print(f"  {lab:6s} n={len(g):5d}  {100*n/len(g):5.1f}%")

print("\n=== WITHIN-LISTING PAIRED TEST (front AND back both published) ===")
pair = [r for r in out if r["both"] and r["back"] is not None]
win = sum(1 for r in pair if abs(r["rise"] - r["drop"]) < abs(r["back"] - r["drop"]))
print(f"  n={len(pair)}  front closer to (outseam-inseam) in {win} ({100*win/max(len(pair),1):.1f}%)")
if pair:
    line("  |front - drop|", [abs(r["rise"] - r["drop"]) for r in pair])
    line("  |back  - drop|", [abs(r["back"] - r["drop"]) for r in pair])
    line("  back - front gap", [r["back"] - r["rise"] for r in pair])

print("\n=== TRUE FRONT RISE (diagnostic-passing, |delta| <= 1.5in) ===")
ok = [r for r in out if abs(r["delta"]) <= 1.5]
sh = [r for r in ok if r["ins"] <= 12]
tr = [r for r in ok if r["ins"] > 12]
for nm2, g in (("ALL bottoms", ok), ("SHORTS (ins<=12)", sh), ("TROUSERS (ins>12)", tr)):
    xs = [r["rise"] for r in g]
    if xs:
        print(f"{nm2:20s} n={len(xs):5d}  p25 {pct(xs,.25):5.2f}in/{pct(xs,.25)*2.54:5.1f}cm  "
              f"MED {pct(xs,.50):5.2f}in/{pct(xs,.50)*2.54:5.1f}cm  "
              f"p75 {pct(xs,.75):5.2f}in/{pct(xs,.75)*2.54:5.1f}cm  "
              f"p90 {pct(xs,.90):5.2f}in/{pct(xs,.90)*2.54:5.1f}cm  "
              f"p95 {pct(xs,.95):5.2f}in/{pct(xs,.95)*2.54:5.1f}cm  max {max(xs):5.2f}")
        print(f"{'':20s}   >=15.75in(40cm): {sum(1 for x in xs if x>=15.75)} "
              f"({100*sum(1 for x in xs if x>=15.75)/len(xs):.1f}%)   "
              f">=13.0in(33cm): {sum(1 for x in xs if x>=13.0)} "
              f"({100*sum(1 for x in xs if x>=13.0)/len(xs):.1f}%)")

print("\n=== SHORTS, diagnostic-passing, sorted by rise DESC (top 25) ===")
for r in sorted(sh, key=lambda r: -r["rise"])[:25]:
    print(f"  {r['rise']:5.2f}in/{r['rise']*2.54:5.1f}cm  ins {r['ins']:5.2f} out {r['out']:5.2f} "
          f"d {r['delta']:+5.2f} [{r['lab']:5s}] {r['br'][:20]:20s} {r['nm'][:42]}")
