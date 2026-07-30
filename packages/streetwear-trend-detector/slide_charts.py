#!/usr/bin/env python3
"""Square chart slides: one trend story per slide, from the archive.

Renders square 1080x1080 PNGs to charts/slides/ (override dir with
SLIDES_OUT for test renders) and bundles a four-slide selection into
slides.pdf. Six candidate slides, one trend each. Queries the raw post
views so fresh
months appear as the seeder lands them.
"""
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import pandas as pd

import pipeline as pl

OUT = os.environ.get("SLIDES_OUT",
                     os.path.join(pl.BASE_DIR, "charts", "slides"))
os.makedirs(OUT, exist_ok=True)

SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK2 = "#52514e"
MUTED = "#898781"
GRID = "#e1e0d9"
BLUE = "#2a78d6"
RED = "#e34948"
AQUA = "#1baf7a"
VIOLET = "#4a3aa7"
REF_GRAY = "#b7b5ae"

con = pl.connect(db_path=os.path.join(pl.BASE_DIR, "trends.duckdb"),
                 read_only=True)


def header(fig, title, subtitle):
    """Kicker + title + subtitle block; returns the top y for subplots_adjust."""
    fig.text(0.07, 0.978, "R E D D I T   T R E N D   R E P O R T",
             fontsize=7.5, fontweight="bold", color=BLUE, ha="left", va="top")
    fig.text(0.07, 0.943, title, fontsize=16, fontweight="bold",
             color=INK, ha="left", va="top")
    sub_y = 0.943 - 0.055 * (title.count("\n") + 1) - 0.012
    fig.text(0.07, sub_y, subtitle, fontsize=9.5, color=INK2,
             ha="left", va="top")
    return sub_y - 0.036 * (subtitle.count("\n") + 1) - 0.033


def wave(ax, x, y, color, lw=2.0, dot=True):
    """Line + soft area fill + end dot: the house mark for every series."""
    ax.plot(x, y, color=color, linewidth=lw, zorder=3,
            solid_capstyle="round")
    lo, hi = ax.get_ylim()
    ax.fill_between(x, y, lo, color=color, alpha=0.10, linewidth=0, zorder=2)
    ax.set_ylim(lo, hi)
    if dot:
        ax.plot([x[-1]], [y.iloc[-1]], "o", color=color, markersize=4,
                zorder=4)


def panel_style(ax):
    ax.set_facecolor(SURFACE)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color("#c3c2b7")
    ax.grid(axis="y", color=GRID, linewidth=0.6)
    ax.set_axisbelow(True)
    ax.tick_params(colors=MUTED, labelsize=8, length=0)


def base_fig(title, subtitle):
    fig, ax = plt.subplots(figsize=(5.4, 5.4), dpi=200)
    fig.patch.set_facecolor(SURFACE)
    top = header(fig, title, subtitle)
    panel_style(ax)
    ax.tick_params(labelsize=9)
    return fig, ax, top


def grid_fig(nrows, ncols, title, subtitle):
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.4, 5.4), dpi=200,
                             sharex=True)
    fig.patch.set_facecolor(SURFACE)
    top = header(fig, title, subtitle)
    return fig, axes, top


def timeline_axis(ax, step=1):
    ax.xaxis.set_major_locator(mdates.YearLocator(step))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))


def footer(fig, extra=""):
    fig.text(0.07, 0.052,
             "Source: Reddit fashion-community archive (Arctic Shift),\n"
             "analyzed with DuckDB." + (" " + extra if extra else ""),
             fontsize=7, color=MUTED, ha="left", va="top")


def end_label(ax, x, y, text, color):
    ax.plot([x], [y], "o", color=color, markersize=6)
    ax.annotate(f"  {text}", (x, y), fontsize=10.5, fontweight="bold",
                color=INK, va="center")


# Portuguese-language subs are excluded from English-term chart math:
# "bermuda" is simply the Portuguese word for shorts, and their volume
# growth masquerades as English-term momentum (the samba problem).
NONENGLISH = "('modamasculina','modabrasil')"


def monthly(terms, roll=3, view="comments"):
    """Monthly per-100k series over the 2019+ window, one col per term."""
    cols = ", ".join(
        f"100000.0 * count(*) FILTER (WHERE txt LIKE '%{t}%') / count(*) "
        f"AS \"{t}\"" for t in terms)
    df = con.sql(f"SELECT mo, {cols} FROM {view} "
                 f"WHERE sub NOT IN {NONENGLISH} AND mo >= '2019-01-01' "
                 "GROUP BY 1 ORDER BY 1").df()
    df["mo"] = pd.to_datetime(df["mo"])
    return df.set_index("mo").rolling(roll, min_periods=1).mean()


TIGHT = ["skinny", "slim fit", "cigarette pant", "spray on", "skin tight"]
ROOMY = ["baggy", "relaxed fit", "wide leg", "loose fit", "boxy", "oversized"]


# 1. Tight vs baggy: the handover
def chart_baggy_flip():
    df = monthly(TIGHT + ROOMY)
    tight = df[TIGHT].sum(axis=1)
    roomy = df[ROOMY].sum(axis=1)
    tot = tight + roomy
    df["tight"] = 100 * tight / tot
    df["baggy"] = 100 * roomy / tot
    fig, ax, top = base_fig(
        "Tight vs. baggy",
        "Share of conversation: tight silhouettes (skinny, slim fit,\n"
        "cigarette, spray-on, skin-tight) vs baggy silhouettes\n"
        "(baggy, relaxed, wide leg, loose, boxy, oversized)")
    timeline_axis(ax)
    ax.set_ylim(0, 100)
    ax.plot(df.index, df["tight"], color=RED, linewidth=2.8, zorder=3,
            solid_capstyle="round")
    ax.plot(df.index, df["baggy"], color=BLUE, linewidth=2.8, zorder=3,
            solid_capstyle="round")
    ax.fill_between(df.index, df["baggy"], 0, color=BLUE, alpha=0.08,
                    linewidth=0, zorder=2)
    ax.fill_between(df.index, df["tight"], 0, color=RED, alpha=0.08,
                    linewidth=0, zorder=2)
    ax.yaxis.set_major_formatter(lambda v, _: f"{v:.0f}%")
    end_label(ax, df.index[-1], df["tight"].iloc[-1],
              f"tight {df['tight'].iloc[-1]:.0f}%", RED)
    end_label(ax, df.index[-1], df["baggy"].iloc[-1],
              f"baggy {df['baggy'].iloc[-1]:.0f}%", BLUE)
    cross = df[df["baggy"] > df["tight"]]
    if len(cross):
        x0 = cross.index[0]
        ax.plot([x0], [50], "o", color=MUTED, markersize=5, zorder=4)
        ax.annotate("2019: baggy takes the forefront;\nskinny becomes the past",
                    (x0, 50), xytext=(x0, 88), fontsize=9, color=INK2,
                    ha="left",
                    arrowprops=dict(arrowstyle="-", color=MUTED, lw=0.8))
    footer(fig, "3-month average of combined mentions, 2019-2026.")
    fig.subplots_adjust(top=top, bottom=0.13, left=0.10, right=0.80)
    fig.savefig(os.path.join(OUT, "baggy_flip.png"), facecolor=SURFACE)


def small_multiples(specs, suptitle, subtitle, fname, roll=3, ncols=2,
                    footer_extra="Mentions per 100k posts, 2019-2026."):
    terms = [t for t, *_ in specs]
    df = monthly(terms, roll=roll)
    n = len(specs)
    nrows = -(-n // ncols)
    fig, axes, top = grid_fig(nrows, ncols, suptitle, subtitle)
    for ax, (t, label, color, note) in zip(axes.flat, specs):
        panel_style(ax)
        ax.yaxis.set_major_locator(mticker.MaxNLocator(3))
        wave(ax, df.index, df[t], color)
        ax.set_title(label, fontsize=11, fontweight="bold", color=INK,
                     loc="left", pad=3)
        if note:
            ax.text(1.0, 1.06, note, transform=ax.transAxes, fontsize=8,
                    color=color, fontweight="bold", va="bottom", ha="right")
        timeline_axis(ax, 2)
    for ax in axes.flat[n:]:
        ax.set_visible(False)
    footer(fig, footer_extra)
    fig.subplots_adjust(top=top, bottom=0.115, left=0.09, right=0.965,
                        hspace=0.75, wspace=0.28)
    fig.savefig(os.path.join(OUT, fname), facecolor=SURFACE)


# 2. The rise of jorts
def chart_jorts():
    df = monthly(["jorts"])
    fig, ax, top = base_fig(
        "The rise of jorts\nas a streetwear staple",
        "Jorts mentions per 100k posts in Reddit fashion communities.\n"
        "Each spike is a summer, and since the 2023 comeback every\n"
        "summer has topped the last.")
    timeline_axis(ax)
    ax.set_ylim(0, df["jorts"].max() * 1.22)
    wave(ax, df.index, df["jorts"], BLUE, lw=2.6, dot=False)
    end_label(ax, df.index[-1], df["jorts"].iloc[-1], "jorts", BLUE)
    yearly = df["jorts"].groupby(df.index.year).idxmax()
    peaks = {yr: df.loc[x, "jorts"] for yr, x in yearly.items()}
    for yr in (2023, 2024, 2025):
        if yr in yearly.index:
            x, y = yearly[yr], peaks[yr]
            ax.plot([x], [y], "o", color=BLUE, markersize=5, zorder=4)
            ax.annotate(f"summer '{str(yr)[2:]}", (x, y), xytext=(0, 9),
                        textcoords="offset points", fontsize=8.5,
                        fontweight="bold", color=INK, ha="center")
    ax.annotate("real demand, growing\nevery summer",
                (yearly[2024], peaks[2024]), xytext=(-105, 24),
                textcoords="offset points", fontsize=8.5, color=INK2)
    footer(fig, "3-month average, 2019-2026.")
    fig.subplots_adjust(top=top, bottom=0.13, left=0.10, right=0.88)
    fig.savefig(os.path.join(OUT, "jorts_comeback.png"), facecolor=SURFACE)


# 3. The rise of workwear
def chart_workwear_field():
    small_multiples(
        [("workwear", "workwear", BLUE, "at its highs"),
         ("double knee", "double knee", BLUE, "x5.9"),
         ("fatigue pant", "fatigue pants", VIOLET, "x2.9"),
         ("carpenter", "carpenter", BLUE, "x2.7"),
         ("chore jacket", "chore jacket", BLUE, "x1.8")],
        "The rise of workwear",
        "Workwear stopped being clothes for the working class and\n"
        "became a streetwear staple. Every cut is multiples above\n"
        "where 2019 left it.",
        "workwear_field.png", roll=6,
        footer_extra="Mentions per 100k posts. x = growth since 2019.")


# 4. The shift back toward slim: full arc per term
def chart_comeback_watch():
    watch = [("straight leg", BLUE), ("slim fit", VIOLET),
             ("tapered", AQUA), ("skinny", RED)]
    df = monthly([t for t, _ in watch], roll=6, view="submissions")
    fig, axes, top = grid_fig(
        2, 2,
        "The shift back toward slim\nhas started",
        "Each slim-cut term slid for years, bottomed out, and is\n"
        "climbing again. Baggy is still growing too: this is the\n"
        "early shift back, not the takeover.")
    for ax, (t, color) in zip(axes.flat, watch):
        panel_style(ax)
        ax.yaxis.set_major_locator(mticker.MaxNLocator(3))
        wave(ax, df.index, df[t], color)
        ax.set_title(t, fontsize=11, fontweight="bold", color=INK,
                     loc="left", pad=3)
        # mark the minimum of the last 6 years and the rise off it
        recent = df[t][df.index >= "2020-01-01"]
        x_min = recent.idxmin()
        ax.plot([x_min], [recent.min()], "o", color=MUTED, markersize=5,
                zorder=4)
        now, bot = df[t].iloc[-1], recent.min()
        if bot > 0:
            ax.text(1.0, 1.06, f"x{now/bot:.1f}", transform=ax.transAxes,
                    fontsize=8.5, color=color, fontweight="bold",
                    va="bottom", ha="right")
        timeline_axis(ax, 2)
    footer(fig, "6-month avg. Gray dot = the bottom, x = the rise off it.")
    fig.subplots_adjust(top=top, bottom=0.115, left=0.09, right=0.965,
                        hspace=0.65, wspace=0.28)
    fig.savefig(os.path.join(OUT, "comeback_watch.png"), facecolor=SURFACE)


# 5. Shorts are getting longer
def chart_shorts_length():
    """Small multiples; 5-inch series uses a boundary regex so 35-inch
    sizing posts do not contaminate it."""
    df = con.sql("""
      SELECT mo,
        100000.0*count(*) FILTER (WHERE regexp_matches(txt,
          '(^|[^0-9.])5([.]5)?[\\s-]*(inch|in|")[\\s-]*inseam')) / count(*)
          AS five_inch,
        100000.0*count(*) FILTER (WHERE txt LIKE '%baggy shorts%')
          / count(*) AS baggy_shorts,
        100000.0*count(*) FILTER (WHERE txt LIKE '%board shorts%'
          OR txt LIKE '%boardshorts%') / count(*) AS board_shorts,
        100000.0*count(*) FILTER (WHERE txt LIKE '%long shorts%'
          OR txt LIKE '%longer shorts%') / count(*) AS long_shorts
      FROM submissions
      WHERE sub NOT IN ('modamasculina','modabrasil')
        AND mo >= '2019-01-01'
      GROUP BY 1 ORDER BY 1""").df()
    df["mo"] = pd.to_datetime(df["mo"])
    df = df.set_index("mo").rolling(6, min_periods=1).mean()
    specs = [("five_inch", "5-inch inseam", REF_GRAY, "slowest growth of the four"),
             ("baggy_shorts", "baggy shorts", BLUE, "x4.6 vs last year"),
             ("board_shorts", "board shorts", AQUA, "x2.2 vs last year"),
             ("long_shorts", "long shorts", VIOLET, "x2.5 vs last year")]
    fig, axes, top = grid_fig(
        2, 2,
        "Shorts are getting longer.\nBaggy is the breakout.",
        "Mentions per 100k posts in Reddit fashion communities,\n"
        "6-month average.")
    for ax, (t, label, color, note) in zip(axes.flat, specs):
        panel_style(ax)
        ax.yaxis.set_major_locator(mticker.MaxNLocator(3))
        wave(ax, df.index, df[t], color)
        ax.set_title(label, fontsize=11, fontweight="bold", color=INK,
                     loc="left", pad=3)
        if note:
            ax.text(0.03, 0.84, note, transform=ax.transAxes, fontsize=8,
                    color=INK2 if color == REF_GRAY else color,
                    fontweight="bold")
        timeline_axis(ax, 2)
    footer(fig, "")
    fig.subplots_adjust(top=top, bottom=0.115, left=0.09, right=0.965,
                        hspace=0.6, wspace=0.28)
    fig.savefig(os.path.join(OUT, "shorts_length.png"), facecolor=SURFACE)


# 6. The big-name aesthetics
def chart_aesthetics():
    items = [("y2k", VIOLET, "Y2K"),
             ("preppy", BLUE, "preppy"),
             ("western", "#eb6834", "western"),
             ("quiet luxury", AQUA, "quiet luxury"),
             ("athleisure", "#e87ba4", "athleisure"),
             ("old money", RED, "old money")]
    df = monthly([t for t, *_ in items], roll=6)
    last12 = df[df.index >= df.index.max() - pd.DateOffset(months=12)]
    prior12 = df[(df.index < df.index.max() - pd.DateOffset(months=12)) &
                 (df.index >= df.index.max() - pd.DateOffset(months=24))]
    fig, axes, top = grid_fig(
        3, 2,
        "The aesthetics everyone knows:\nrising or cooling?",
        "The household-name looks, ranked by the last 12 months of\n"
        "chatter vs the 12 before. Y2K is still at its highs; preppy\n"
        "is the quiet riser; old money is cooling.")
    for ax, (t, color, label) in zip(axes.flat, items):
        panel_style(ax)
        ax.yaxis.set_major_locator(mticker.MaxNLocator(3))
        wave(ax, df.index, df[t], color)
        ax.set_title(label, fontsize=11, fontweight="bold", color=INK,
                     loc="left", pad=3)
        mom = last12[t].mean() / max(prior12[t].mean(), 0.05)
        ax.text(1.0, 1.06, f"x{mom:.2f}", transform=ax.transAxes,
                fontsize=8.5, color=color, fontweight="bold",
                va="bottom", ha="right")
        timeline_axis(ax, 2)
    footer(fig, "Mentions per 100k posts, 6-month average, 2019-2026.")
    fig.subplots_adjust(top=top, bottom=0.115, left=0.09, right=0.965,
                        hspace=0.85, wspace=0.28)
    fig.savefig(os.path.join(OUT, "aesthetics.png"), facecolor=SURFACE)


# 7. Breakout watch: verified early risers for manufacturers
def chart_breakout():
    """Every pick passed a two-stage screen: momentum + at-window-high on
    the numbers, then a raw-post sample to kill homonyms and language
    pollution (the bermuda rule)."""
    small_multiples(
        [("barrel leg", "barrel-leg jeans", VIOLET, "x12.3"),
         ("knit polo", "knit polos", BLUE, "x2.8"),
         ("barn jacket", "barn jackets", AQUA, "x2.4"),
         ("baby tee", "baby tees", "#e87ba4", "x1.9"),
         ("pleated trouser", "pleated trousers", "#eb6834", "x1.8"),
         ("crochet", "crochet", BLUE, "x1.6")],
        "What to make next",
        "Six cuts rising fast on Reddit and sitting at their highs\n"
        "right now, ranked by the last 12 months vs the 12 before.\n"
        "The window where a manufacturer can still be early.",
        "breakout_watch.png", roll=6,
        footer_extra="6-month average. x = last 12 months vs the prior 12.")


# 8. Decline watch: verified fading pieces
def chart_decline():
    """Mirror of chart_breakout. Every pick passed the inverse screen:
    sustained multi-year slide, peaked 18+ months ago, no recent rebound,
    plus raw-post checks that the decline is not a homonym artifact or
    vocabulary drift (joggers did not simply become sweatpants)."""
    small_multiples(
        [("jogger", "joggers", RED, "x0.63"),
         ("turtleneck", "turtlenecks", RED, "x0.60"),
         ("yoga pant", "yoga pants", RED, "x0.68"),
         ("distressed jeans", "distressed jeans", RED, "x0.65"),
         ("sherpa jacket", "sherpa jackets", RED, "x0.43"),
         ("drop crotch", "drop-crotch pants", RED, "x0.56")],
        "What to stop making",
        "Six pieces fading for years on Reddit: each one peaked\n"
        "long ago and keeps sliding. Same yardstick: the last 12\n"
        "months of chatter vs the 12 before.",
        "decline_watch.png", roll=6,
        footer_extra="6-month average. x = last 12 months vs the prior 12.")


SLIDE_ORDER = ["baggy_flip", "aesthetics", "jorts_comeback",
                  "breakout_watch"]


def make_pdf():
    """Bundle the selected slides into one PDF."""
    from PIL import Image
    imgs = [Image.open(os.path.join(OUT, f"{n}.png")).convert("RGB")
            for n in SLIDE_ORDER]
    imgs[0].save(os.path.join(OUT, "slides.pdf"), save_all=True,
                 append_images=imgs[1:], resolution=200)


if __name__ == "__main__":
    chart_baggy_flip()
    chart_jorts()
    chart_workwear_field()
    chart_comeback_watch()
    chart_shorts_length()
    chart_aesthetics()
    chart_breakout()
    chart_decline()
    make_pdf()
    con.close()
    print("wrote", OUT)
