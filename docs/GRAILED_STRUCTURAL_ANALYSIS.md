# The Grailed Corpus: Structure, Vocabulary, and What It Corrects

*An analysis of 1,264,521 realized sales across 988 brands, built to
resist the concentration that makes most resale analysis a study of eight
companies. Companion to the Reddit discourse charts in
streetwear-trend-detector. 2026-08-01.*

Reddit tells you what people **say**. Grailed tells you what they **paid**.
This document is the second half: the structured metadata behind the
conversation, and a correction to an earlier finding in this project that
used a weaker method.

---

## 1. The saturation problem, measured

The first honest finding is about the instrument, not the market.

| Cut | Share of all realized sales |
|---|---|
| Top 8 brands | **68.4%** |
| Top 20 | 91.5% |
| Top 50 | 97.3% |
| Top 100 | 98.9% |

988 brands are represented. **223 have thirty or more sales.** Nike alone
is 20.1% of every dollar-moment in the corpus; Supreme 12.8%; then Adidas,
Jordan, Chrome Hearts, Bape, Balenciaga, Rick Owens.

Two causes, and they must be separated:

1. **Real market structure.** Grailed genuinely concentrates. Hype brands
   turn over; designer archive accumulates.
2. **An artifact of the collection method.** The sold backfill was planned
   over the top twenty brands (6,060 partitions). Brands outside that
   scope appear only where they surface inside those partitions.

Either way the consequence is identical and severe: **any volume-weighted
statistic computed on this corpus is a statistic about eight companies.**
Left uncorrected, "the market" would mean Nike.

**The correction used throughout this document:** every headline number is
computed *within* a brand and then aggregated across brands with **equal
weight**. A word earns its premium by lifting price inside Nike *and*
inside Stone Island *and* inside Lemaire — not by being the word expensive
brands happen to use. Alongside premium, two guards:

- **Breadth** — how many distinct brands use the term enough to measure.
- **Consistency** — the share of those brands where it actually lifts price.

A term with a high premium in three brands is jargon. A term that lifts in
93% of eighty-nine brands is market vocabulary.

*(chart: `charts/grailed_saturation.png`)*

---

## 2. A correction to an earlier finding

An earlier version of this analysis reported that **"oversized" clears 1.76×
the category median**. That number came from comparing oversized-titled
listings against the median of all sold tops.

Under the brand-normalized method, **"oversized" is 1.04× with 52%
consistency** — a coin flip.

Both numbers are arithmetically correct; they answer different questions.
The first measures *who uses the word*: Balenciaga, Raf Simons, Off-White
— expensive houses. It was a proxy for brand, not a property of the word.
The second measures the question that matters: **inside the same
brand, does this word travel with a higher price?** For "oversized," it
essentially does not.

This is Simpson's paradox, and it is exactly the saturation trap of
section 1. The revised table for the vocabulary examined so far:

| Term | Naive | **Brand-normalized** | Breadth | Consistency | Verdict |
|---|---|---|---|---|---|
| oversized | 1.76× | **1.04×** | 25 brands | 52% | neutral |
| washed | 1.53× | **0.98×** | 22 | 50% | neutral |
| garment (-dyed/-washed) | 1.42× | **1.36×** | 5 | 80% | holds, narrow |
| distressed | 1.29× | **0.98×** | 30 | 43% | neutral |
| boxy | 0.59× | **0.87×** | 16 | 44% | weak, confirmed |
| vintage | 0.53× | **0.85×** | 60 | **15%** | confirmed dead |
| luxury | 0.91× | **0.58×** | 11 | **0%** | actively negative |
| essential(s) | 0.41/1.04× | **0.72 / 0.76×** | 8 / 7 | 12% / 14% | confirmed dead |
| suede | — | **1.27×** | 25 | 72% | strong |
| leather | — | **1.35×** | 36 | 86% | strong |
| jacket | — | **1.70×** | **89** | **93%** | strongest in corpus |

The guidance that survives intact: *don't say vintage, don't say luxury,
don't say essential.* The guidance that changes: **"oversized" is not a
price word.** It is a fit description — accurate, searchable, worth using
for findability — but it is not doing the work the earlier number implied.

---

## 3. What words are actually worth

*(chart: `charts/grailed_term_premium_breadth.png`)*

Scoring 1,155 terms that clear the breadth gate (≥5 brands, ≥15 sales
each), one pattern dominates everything:

**Material and garment-class words carry value. Styling adjectives do
not.**

**The premium tier — all near-perfect consistency:**

| Term | Premium | Brands | Consistency |
|---|---|---|---|
| shearling | 3.21× | 10 | 100% |
| overcoat | 2.89× | 6 | 100% |
| lambskin | 2.66× | 6 | 100% |
| varsity | 2.40× | 20 | 95% |
| puffer | 2.16× | 28 | 93% |
| parka | 2.15× | 19 | 100% |
| bomber | 1.97× | 32 | 94% |
| **jacket** | **1.70×** | **89** | **93%** |
| leather | 1.35× | 36 | 86% |
| suede | 1.27× | 25 | 72% |
| denim | 1.25× | 45 | 71% |
| wool | 1.17× | 36 | 64% |
| hoodie | 1.17× | 80 | 72% |

**The discount tier:**

| Term | Premium | Consistency |
|---|---|---|
| sticker | 0.16× | 8% |
| stickers | 0.27× | 0% |
| magazine | 0.33× | 0% |
| socks | 0.40× | 5% |
| blank | 0.44× | 0% |
| basic | 0.49× | 11% |
| **luxury** | **0.58×** | **0%** |
| tee | 0.72× | 7% |

Three readings worth stating plainly:

**"Jacket" is the single most valuable word in resale.** 1.70×, across 89
of the measurable brands, lifting price in 93% of them. Outerwear is the
one category where every brand — hype, designer, workwear, technical —
commands a premium. If a label ever asks what the highest-leverage
product decision is, it is not a better tee. It is a jacket.

**"Luxury" lifts price in zero brands out of eleven.** Not "weakly" —
zero. Kapferer's anti-law that luxury never compares itself, tested
against 1,133 listings and confirmed absolutely. The market pays for
evidence, not for the claim.

**"Tee" itself is a discount signal** — 0.72× across 103 brands, lifting
in 7%. The word names the cheapest thing in the closet. Which means a
premium-priced tee is not competing on its category word; it is competing
entirely on everything else the title says.

---

## 4. The long tail speaks a different language

*(chart: `charts/grailed_head_vs_tail.png`)*

Comparing term premiums inside the top 8 brands against brands ranked 9+
(≥200 sales each), 740 terms overlap — and they do not pay the same.

**Worth substantially more OUTSIDE the big eight:**

| Term | Top 8 | Brands 9+ |
|---|---|---|
| north (face) | 0.73× | **2.05×** |
| shearling | 2.43× | **3.71×** |
| biker | 1.50× | **2.50×** |
| racing | 1.14× | **2.19×** |
| python | 1.45× | **2.38×** |
| painted | 1.06× | **2.04×** |
| technical | 1.09× | **1.88×** |
| hiking | 0.74× | **1.58×** |
| field | 0.92× | **1.81×** |

**Worth more INSIDE the big eight:** wheat, scott, shark, chrome, foam,
chicago, zebra, moon — every one of them a **colorway or model name**
(Yeezy Wheat, Travis Scott, Bape Shark, Chrome Hearts, Yeezy Foam Runner,
Jordan Chicago).

That contrast is the finding of this section. **The head of the market
pays for proper nouns. The tail pays for materials and function.** Inside
the big eight, value lives in knowing *which drop* — a lexicon of
codenames legible only to insiders. Outside it, value lives in what a
garment is *made of* and what it is *for*: shearling, python, technical,
hiking, field, biker.

For a brand with no proper nouns yet — no Chicago, no Shark — this is the
strategic map. **You cannot compete in the head's vocabulary; it is
closed by definition.** You compete in the tail's, where the words that
pay are the ones you can actually earn with a spec sheet.

---

## 5. Reading it through the greats

**Derek Guy — quality literacy.** He argues taste is "a social language"
with grammatical rules. The data says the grammar of value is material
and construction: shearling, lambskin, wool, denim, leather, and every
outerwear class word. His pedagogy — teach people what fabric and
construction mean — is not merely educational; it is a description of
what the market already rewards, brand held constant.

**Kapferer & Bastien — the anti-laws.** "The greater the inaccessibility
the greater the desire," and never compare. Luxury at 0.58× with 0%
consistency is the cleanest empirical confirmation in this document: the
word performs *worse* than saying nothing. Naming the tier destroys it.

**Margiela — "luxury is the perfect balance between quality and comfort;
add timelessness."** The premium words are durable-goods words. The
discount words (sticker, poster, magazine, blank, basic) are the
merchandise of a moment. The corpus separates the artifact from the
souvenir, and prices them an order of magnitude apart.

**Marx — status and the dark broadcaster.** The head/tail split is his
model rendered in prices: the big eight trade on broadcast-derived proper
nouns, where value is conferred by cultural events outside the garment.
The tail trades on properties *inside* the garment. Broadcast value is
faster and larger; intrinsic value is available to anyone who can build
it.

**Edelkoort — exceptions foreshadow, ~20% is the phase transition.**
Applied here: watch terms that are high-consistency but still narrow.
"Shearling" at 3.21×/100% across only ten brands, "overcoat" at
2.89×/100% across six — these are behaving like premium vocabulary that
has not yet spread. That profile (high consistency, low breadth, rising)
is the early-warning signature to monitor.

**Abloh — the 3% edit, and the tourist/purist test.** The head's
colorway-name premium is the purist's lexicon: "wheat," "chicago,"
"shark" mean nothing to a tourist and everything to an insider. The
tail's material premium is legible to both. A brand without insider
codenames should speak the legible language first and earn its codenames
later.

---

## 6. What Grailed adds to the Reddit picture

The two corpora answer different questions, and the pairing is the point.

| | Reddit (67M comments) | Grailed (1.26M sales) |
|---|---|---|
| Measures | attention | money |
| Unit | mention | realized price |
| Strength | leading indicator, why people care | ground truth, what it was worth |
| Weakness | talk ≠ purchase | concentrated, lagging |

Three concrete joins now available:

1. **Discourse breakout → price response.** "Garment dye," "oversized
   fit," "french terry," "acid wash" all broke out in the Reddit corpus
   in April 2026. The Grailed monthly medians say whether realized prices
   followed. Where discourse rises and price does not, the trend is
   conversation without conversion.
2. **Suede as the confirmed case.** Reddit z-score 6.5 (emerging);
   Grailed 1.27× across 25 brands at 72% consistency. Attention *and*
   money, agreeing. That is the strongest possible signal, and it is the
   one the trend press independently called the status texture of the
   cycle.
3. **The vintage divergence.** Reddit's most-used vocabulary and
   Grailed's worst-paying word are the same word. High talk, negative
   price. Discourse volume is not value — this pairing is what proves it.

*(charts: `grailed_term_price_multiples.png` for monthly realized medians;
`grailed_price_tier_mix.png` for what price bands actually clear)*

---

## 7. Predictions, stated so they can be wrong

1. **Outerwear vocabulary keeps its premium through 2027.** Jacket,
   parka, puffer, bomber, shearling all carry near-total cross-brand
   consistency — this is structural, not cyclical. *Falsified if* the
   jacket premium drops under 1.4× or consistency below 80%.
2. **The oversized premium does not return, because it was never there.**
   Runways have turned slim; the corpus says the word never commanded a
   within-brand premium to lose. Expect it to become purely descriptive.
   *Falsified if* brand-normalized "oversized" exceeds 1.2× with >65%
   consistency.
3. **Material words gain as the formality drift continues.** Wool, suede,
   corduroy, sateen sit in the register the trend press calls poetcore
   and the Reddit data shows drifting formal. *Falsified if* wool/suede
   premiums fall below 1.1× by mid-2027.
4. **Head/tail vocabulary divergence widens.** As drop culture
   consolidates around fewer proper nouns, the tail's material premium
   should strengthen. *Falsified if* the top overlap terms converge.
5. **Sticker/poster/blank stay at 0.2–0.5×.** Merch-adjacent goods are
   structurally cheap. The corollary for any brand: never let accessories
   carry the brand's price story. *Falsified if* any of them clears 0.8×.

---

## 8. Method, so it can be checked

- Source: `listing_snapshots` joined to `resale_listings`, `status='sold'`,
  `sold_price > 0`. 1,264,521 rows, 988 brands, June 2017 – August 2026.
- Titles tokenized with the product-clustering tokenizer; brand tokens and
  transaction noise (size, nwt, obo, shipping, final, drop…) removed.
- **Within-brand premium:** for each (brand, term) with ≥15 sales, the
  median term price divided by that brand's overall median. Aggregated as
  the median across brands with ≥30 sales; terms require ≥5 qualifying
  brands.
- Breadth = qualifying brand count. Consistency = share of qualifying
  brands where the ratio exceeds 1.0.
- Head/tail: top 8 by volume vs all other brands with ≥200 sales.
- **Known limits.** Sold capture was scoped to the top twenty brands, so
  the long tail is under-sampled — tail findings are directional, not
  exhaustive. Title text is seller-written, so terms measure *how sellers
  describe*, not verified garment attributes. Realized price is a sale,
  not a margin. Ask-side data for these sales is not joined in this
  analysis.

The charts referenced above are in `charts/`. The one-off analysis scripts
that produced this snapshot are not part of the repository; the method above
is sufficient to reproduce the figures from the two tables named.
