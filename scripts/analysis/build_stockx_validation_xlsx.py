"""Build an Excel workbook that INDEPENDENTLY revalidates the DuckDB numbers.

The point is not to restate what DuckDB said. Each validation row carries
the DuckDB value in one column and an Excel formula computing the same
quantity from the raw rows in another, plus a difference and a PASS/FAIL.
If the two disagree the workbook says so, which is the only way agreement
counts as evidence.

Excel's MEDIAN and SLOPE are genuinely different implementations from
DuckDB's median() and regr_slope(), so matching values mean the pipeline
arithmetic holds up under a second engine.
"""
from __future__ import annotations

import os
import pathlib

import duckdb
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HERE = pathlib.Path(__file__).parent
# DB and CSV paths come from the environment so these scripts are runnable
# from anywhere; the analysis database is a working artifact, not repo data.
DB = pathlib.Path(os.environ.get("FMI_STOCKX_DB", "data/stockx_analysis.duckdb"))
OUT = pathlib.Path(os.environ.get("FMI_STOCKX_XLSX", "data/stockx_validation.xlsx"))
AS_OF = "2019-02-13"
WINDOW = 180

BOLD = Font(name="Arial", bold=True)
BODY = Font(name="Arial")
HDR_FILL = PatternFill("solid", fgColor="DDDDDD")
NOTE_FILL = PatternFill("solid", fgColor="FFF2CC")

c = duckdb.connect(str(DB), read_only=True)


def style_header(ws, row=1):
    for cell in ws[row]:
        if cell.value is not None:
            cell.font = BOLD
            cell.fill = HDR_FILL
            cell.alignment = Alignment(vertical="center", wrap_text=True)


def autosize(ws, maximum=52):
    for col in ws.columns:
        letter = get_column_letter(col[0].column)
        width = max((len(str(cell.value)) for cell in col if cell.value is not None), default=8)
        ws.column_dimensions[letter].width = min(max(width + 2, 10), maximum)


wb = Workbook()

# ---------------------------------------------------------------- README
ws = wb.active
ws.title = "README"
lines = [
    ("StockX resale transactions: pipeline validation and findings", True),
    ("", False),
    ("Source: the transaction extract StockX published for its 2019 data contest,", False),
    ("redistributed on Hugging Face (iz05/stockx_sneakers_preprocessed).", False),
    ("Loaded by fmi.capture.imports.stockx_contest_csv into sale_events plus a", False),
    ("source-native stockx_transactions staging table.", False),
    ("", False),
    ("Scope and limits, stated up front:", True),
    ("  99,956 transactions, 2017-09-01 to 2019-02-13. It will never advance.", False),
    ("  Two brands only (Yeezy, Off-White), so this is sneaker resale and does", False),
    ("  NOT stand in for archive designer menswear.", False),
    ("  Sales only: there is no listing or supply side, so sell-through and", False),
    ("  inventory age are NOT computable from this dataset.", False),
    ("  OrderDate has no time component, so every sold_at_precision is 'date'.", False),
    ("  Product identity is the colorway (50 distinct), not StockX's coarser", False),
    ("  ProductId (28), which merges up to 8 colorways whose medians span", False),
    ("  285 to 450 dollars.", False),
    ("", False),
    ("How the Validation sheet works:", True),
    ("  Column D is what DuckDB computed. Column E is an Excel formula", False),
    ("  recomputing the same quantity from the RawData sheet. Column F is the", False),
    ("  difference and column G is PASS/FAIL. Excel MEDIAN and SLOPE are", False),
    ("  separate implementations from DuckDB median() and regr_slope(), so", False),
    ("  agreement is independent corroboration, not a restatement.", False),
]
for i, (text, bold) in enumerate(lines, start=1):
    cell = ws.cell(row=i, column=1, value=text)
    cell.font = BOLD if bold else BODY
ws.column_dimensions["A"].width = 78

# -------------------------------------------------------------- RawData
# Raw rows for the products the Validation sheet recomputes. Kept to the
# five highest-volume colorways so the file stays openable while still
# giving Excel real rows to work on.
products = [r[0] for r in c.execute(
    """SELECT product_id FROM stockx_transactions
       WHERE sold_date <= DATE '%s' AND sold_date > DATE '%s' - %d
       GROUP BY 1 ORDER BY count(*) DESC LIMIT 5""" % (AS_OF, AS_OF, WINDOW)
).fetchall()]

raw = c.execute(
    """SELECT product_id, sold_date, CAST(sold_price AS DOUBLE), size_label, buyer_region,
              CAST(retail_price AS DOUBLE), days_from_release
       FROM stockx_transactions
       WHERE product_id IN ({ph})
         AND sold_date <= DATE '{a}' AND sold_date > DATE '{a}' - {w}
       ORDER BY product_id, sold_date""".format(
        ph=",".join(f"'{p}'" for p in products), a=AS_OF, w=WINDOW
    )
).fetchall()

wsr = wb.create_sheet("RawData")
wsr.append(["product_id", "sold_date", "sold_price", "size", "region",
            "retail_price", "days_from_release", "ln_price", "day_number"])
style_header(wsr)
for i, row in enumerate(raw, start=2):
    wsr.append(list(row))
    # Helper columns Excel's own SLOPE will consume, as formulas so the
    # regression inputs are visibly derived rather than pasted.
    wsr.cell(row=i, column=8, value=f"=LN(C{i})")
    wsr.cell(row=i, column=9, value=f"=B{i}-DATE(1970,1,1)")
for col in ("A", "B", "C", "D", "E", "F", "G", "H", "I"):
    for cell in wsr[col][1:]:
        cell.font = BODY
wsr.freeze_panes = "A2"
autosize(wsr, 30)
last = len(raw) + 1

# ------------------------------------------------------------ Validation
wsv = wb.create_sheet("Validation")
wsv.append(["#", "Check", "Product / scope", "DuckDB value", "Excel recomputation",
            "Difference", "Result"])
style_header(wsv)

checks: list[tuple[str, str, float, str]] = []

# Row count and price sum over the whole raw slice.
checks.append(("Transaction count", "all 5 products, 180d window",
               float(len(raw)), f"=COUNT(RawData!C2:C{last})"))
checks.append(("Sum of sold prices", "all 5 products, 180d window",
               float(c.execute(
                   """SELECT round(sum(sold_price),2) FROM stockx_transactions
                      WHERE product_id IN ({ph}) AND sold_date <= DATE '{a}'
                        AND sold_date > DATE '{a}' - {w}""".format(
                       ph=",".join(f"'{p}'" for p in products), a=AS_OF, w=WINDOW)
               ).fetchone()[0]),
               f"=ROUND(SUM(RawData!C2:C{last}),2)"))

# Per-product median and price velocity, the two metrics that matter most.
for p in products:
    med = float(c.execute(
        "SELECT median(sold_price) FROM stockx_transactions WHERE product_id=? "
        "AND sold_date <= DATE '%s' AND sold_date > DATE '%s' - %d" % (AS_OF, AS_OF, WINDOW),
        [p]).fetchone()[0])
    checks.append((
        "Median sold price", p, round(med, 2),
        f'=ROUND(MEDIAN(IF(RawData!$A$2:$A${last}="{p}",RawData!$C$2:$C${last})),2)',
    ))
for p in products:
    slope = float(c.execute(
        """SELECT regr_slope(ln(CAST(sold_price AS DOUBLE)), epoch(sold_date)/86400.0)
           FROM stockx_transactions WHERE product_id=?
             AND sold_date <= DATE '%s' AND sold_date > DATE '%s' - %d""" % (AS_OF, AS_OF, WINDOW),
        [p]).fetchone()[0])
    checks.append((
        "Price velocity (ln slope/day)", p, round(slope, 8),
        f'=ROUND(SLOPE(IF(RawData!$A$2:$A${last}="{p}",RawData!$H$2:$H${last}),'
        f'IF(RawData!$A$2:$A${last}="{p}",RawData!$I$2:$I${last})),8)',
    ))

for i, (label, scope, duck, formula) in enumerate(checks, start=2):
    wsv.cell(row=i, column=1, value=i - 1).font = BODY
    wsv.cell(row=i, column=2, value=label).font = BODY
    wsv.cell(row=i, column=3, value=scope).font = BODY
    wsv.cell(row=i, column=4, value=duck).font = BODY
    # Array-entered semantics: MEDIAN(IF(...)) and SLOPE(IF(...)) need to
    # evaluate over the whole range, which LibreOffice and Excel both do
    # here because the formula is written as a single array expression.
    wsv.cell(row=i, column=5, value=formula).font = BODY
    wsv.cell(row=i, column=6, value=f"=ROUND(ABS(D{i}-E{i}),8)").font = BODY
    wsv.cell(row=i, column=7, value=f'=IF(F{i}<=0.00000001,"PASS","FAIL")').font = BODY

n = len(checks) + 1
summary = n + 2
wsv.cell(row=summary, column=2, value="Checks passing").font = BOLD
wsv.cell(row=summary, column=4, value=f'=COUNTIF(G2:G{n},"PASS")&" of "&{len(checks)}').font = BOLD
wsv.cell(row=summary, column=2).fill = NOTE_FILL
wsv.cell(row=summary, column=4).fill = NOTE_FILL
autosize(wsv)

# -------------------------------------------------------------- Findings
def add_table(title, headers, rows, notes=()):
    ws = wb.create_sheet(title[:31])
    ws.cell(row=1, column=1, value=title).font = BOLD
    ws.append([])
    ws.append(list(headers))
    style_header(ws, 3)
    for r in rows:
        ws.append([None if v is None else (float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v) for v in r])
    for row in ws.iter_rows(min_row=4):
        for cell in row:
            cell.font = BODY
    if notes:
        start = ws.max_row + 2
        for j, note in enumerate(notes):
            cell = ws.cell(row=start + j, column=1, value=note)
            cell.font = BODY
            cell.fill = NOTE_FILL
    autosize(ws)
    return ws


add_table(
    "Finding 1 - brand resale multiple",
    ["brand", "transactions", "median resale", "median retail", "multiple"],
    c.execute("""SELECT brand, count(*), median(sold_price), median(retail_price),
                        round(median(sold_price)/median(retail_price),2)
                 FROM stockx_transactions GROUP BY 1 ORDER BY 2 DESC""").fetchall(),
    ["Off-White carries a 3.59x median multiple against 1.44x for Yeezy, on a LOWER",
     "retail base (170 vs 220). Scarcity, not retail price, is doing the work."],
)

add_table(
    "Finding 2 - release decay",
    ["window", "transactions", "median price", "median multiple"],
    c.execute("""SELECT CASE WHEN days_from_release<0 THEN '0 pre-release'
                    WHEN days_from_release<30 THEN '1 0-30d' WHEN days_from_release<90 THEN '2 30-90d'
                    WHEN days_from_release<180 THEN '3 90-180d' WHEN days_from_release<365 THEN '4 180-365d'
                    ELSE '5 365d+' END, count(*), median(sold_price),
                    round(median(sold_price/retail_price),2)
                 FROM stockx_transactions WHERE retail_price>0 GROUP BY 1 ORDER BY 1""").fetchall(),
    ["NOT a monotonic decay. Pre-release trades at 3.26x, collapses to 1.68x in the",
     "first 30 days as supply floods, RECOVERS to 2.0x between 90 and 365 days as",
     "supply dries up, then falls to 1.32x after a year.",
     "A model assuming prices only fall after release would misprice the 90-365d window."],
)

add_table(
    "Finding 3 - size curve",
    ["size", "transactions", "median price"],
    c.execute("""SELECT CAST(size_label AS DOUBLE), count(*), median(sold_price)
                 FROM stockx_transactions WHERE silhouette_id='boost-350-v2'
                 GROUP BY 1 HAVING count(*)>200 ORDER BY 1""").fetchall(),
    ["A smile, not a line: the cheapest sizes are the middle of the run (7.5-8.0 at",
     "275-278) while both tails cost more (size 14 at 320). Thin supply at the",
     "extremes outweighs thin demand. Held to one silhouette so product mix cannot",
     "explain the shape."],
)

add_table(
    "Finding 4 - regional spread",
    ["buyer region", "transactions", "median price"],
    c.execute("""SELECT buyer_region, count(*), median(sold_price)
                 FROM stockx_transactions GROUP BY 1 HAVING count(*)>=500
                 ORDER BY 3 DESC""").fetchall(),
    ["Delaware tops the table at 434 against Louisiana at 330, a 31 percent spread.",
     "Delaware has no state sales tax, so part of this is likely tax geography and",
     "reshipping rather than local taste. Treat as a hypothesis, not a taste signal."],
)

add_table(
    "Finding 5 - market trend by quarter",
    ["quarter", "transactions", "median price", "median multiple"],
    c.execute("""SELECT date_trunc('quarter', sold_date)::DATE, count(*), median(sold_price),
                        round(median(sold_price/retail_price),2)
                 FROM stockx_transactions WHERE retail_price>0 GROUP BY 1 ORDER BY 1""").fetchall(),
    ["The clearest signal in the dataset. Median peaks at 500 (2.18x) in Q2 2018,",
     "then falls to 284 (1.31x) by Q4 2018 while quarterly volume nearly triples",
     "from 11,643 to 32,492. Price down 43 percent on 3x volume is a supply-driven",
     "repricing, not a demand collapse.",
     "Q3 2017 is only 697 transactions, so treat its 3.18x as thin-sample."],
)

add_table(
    "Finding 6 - velocity by colorway",
    ["colorway", "transactions", "ln slope per day", "percent per 30d"],
    c.execute("""WITH s AS (SELECT product_id, ln(CAST(sold_price AS DOUBLE)) lp,
                                   epoch(sold_date)/86400.0 t
                            FROM stockx_transactions
                            WHERE sold_date <= DATE '%s' AND sold_date > DATE '%s' - %d)
                 SELECT product_id, count(*), round(regr_slope(lp,t),6),
                        round((exp(regr_slope(lp,t)*30)-1)*100,2)
                 FROM s GROUP BY 1 HAVING count(*)>=100
                 ORDER BY 3 DESC""" % (AS_OF, AS_OF, WINDOW)).fetchall(),
    ["Dispersion WITHIN one collaboration is larger than between brands: Off-White",
     "Air Force 1 Black runs +13.77 percent per 30 days while Off-White Air Max 90",
     "Desert Ore runs -21.03 percent. Brand-level averages hide this completely,",
     "which is the argument for colorway-level identity.",
     "This is the metric the silhouette-level bug was corrupting."],
)

wb.save(OUT)
print("wrote", OUT)
print("validation checks:", len(checks))
print("raw rows:", len(raw))
print("products:", products)
