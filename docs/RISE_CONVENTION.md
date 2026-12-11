# RISE_CONVENTION

**What an unqualified "rise" means, what a real men's front rise measures, and where a high rise begins.**

Written 2026-08-02. Tests whether a 40 cm front rise occurs in the market.

**Why this is in a market-intelligence repository.** Resale listings quote garment measurements in free text, and a seller's bare "rise" can mean front rise or back rise. Before listing text can be used as a measurement signal, the engine needs to know which one an unqualified figure means and what range is normal. This study answers that from the corpus and from published size charts, and it is also a worked example of how far free-text extraction can be trusted.

Everything below was derived from the corpus and from primary brand charts as of 2026-08-02. Where two readings of a chart conflict, the conflict is named rather than smoothed.

---

## 0. Read this first: there is no structured measurement data

`listing_snapshots.measurements_json` exists as a column and is **NULL in 2,564,257 of 2,564,257 rows — 100% empty, zero populated** (measured 2026-08-02). It is an unfilled scaffold, not a data source.

Every corpus number here was regex-extracted from `resale_listings.description` free text — what an individual seller typed, with no measuring protocol, no tolerance control, no verification. The corpus is **Grailed only** (2,563,619 listings, 100% of rows; 1,332,862 carry any description). No claim here is a claim about the resale market generally.

| funnel stage | n |
|---|---|
| listings total | 2,563,619 |
| with a description | 1,332,862 |
| description mentions "rise" | 13,654 |
| … and "inseam" | 8,461 |
| … and an outseam / total-length term | 2,202 |
| parsed to a rise + inseam + outseam triple | **1,544** |
| … labelled "front rise" | 1,015 |
| … bare "rise", no qualifier | 526 |
| … "back rise" with no front rise alongside | 3 |
| publishing front **and** back **and** inseam **and** outseam | 105 |

The diagnostic runs on ~11% of rise-mentioning listings — the ones verbose enough to publish three measurements. Those sellers are plausibly more careful than average, which makes every contamination rate below a **floor, not a ceiling**.

---

## 1. THE VERDICT

An unqualified **"rise"** in a resale listing means **front rise**, measured from the top edge of the front waistband down to the crotch-seam intersection with the garment laid flat — waistband included. **Confidence: high, and established empirically rather than asserted.** Running the diagnostic `outseam − inseam` against the quoted number across 1,544 parsed listings, the 526 bare-"rise" quotes sit at a median **+1.00 in** above `outseam − inseam` and the 1,015 explicitly front-labelled quotes sit at **+0.75 in** — the two distributions are indistinguishable at every decile (bare: −0.50 / 0.00 / +1.00 / +1.50 / +2.73; front: −1.00 / 0.00 / +0.75 / +1.57 / +2.50), and the share of quotes behaving like a back rise is **10.5% for bare "rise" versus 9.7% for explicitly front-labelled "rise"** — dropping the qualifier adds no measurable back-rise contamination. In the 105 listings publishing front rise, back rise, inseam and outseam together, the front rise is the number closer to `outseam − inseam` in **101 of 105 (96.2%)**, median absolute error 1.00 in against 4.50 in for the back rise. The systematic **+0.75 to +1.00 in** offset is geometry, not error: front rise runs down the curved centre-front/fly seam and over the waistband, while `outseam − inseam` is the straight vertical drop at the side seam. The correct relation is `front rise ≈ (outseam − inseam) + ~0.9 in`, **not** `outseam = rise + inseam`. The residual ~10% who write "rise" and hand you a back rise is why a single listing is never evidence — only the aggregate is.

---

## 2. THE DIAGNOSTIC, AND THE PROOF THAT IT WORKS

**Test:** for any listing quoting rise **and** inseam **and** outseam/total length, compute `delta = quoted_rise − (outseam − inseam)`.

- `delta` near zero (**−1.5 to +1.5 in**) → **front rise**
- `delta` above **+2.5 in** → back rise, total rise, or a drop crotch
- `delta` strongly negative → parse failure, not a garment fact

**Why it is licensed.** Front rise and outseam terminate at the *same point* — the top of the waistband — and both start from the crotch line. Standard & Strange publish this explicitly in [How We Measure](https://standardandstrange.com/pages/how-we-measure): front rise is *"From the Top of the Front-Waistband to the Crotch Seam Intersection"*; inseam is *"Full Leg, from Crotch to Hem"*. Subtracting inseam from outseam reconstructs the front rise up to the curve allowance.

**Validation — the test was tested before it was used.** 105 corpus listings publish front rise, back rise, inseam and outseam simultaneously:

| measure | n | p10 | p25 | median | p75 | p90 |
|---|---|---|---|---|---|---|
| \|front rise − (outseam−inseam)\| | 105 | 0.00 | 0.50 | **1.00** | 1.50 | 2.50 |
| \|back rise − (outseam−inseam)\| | 105 | 2.00 | 3.00 | **4.50** | 5.51 | 6.61 |

Front rise is the closer of the two in **101 of 105 = 96.2%**. The populations are cleanly separated. The diagnostic discriminates.

**Delta by label, all 1,544 parsed listings, inches:**

| label | n | p10 | p25 | median | p75 | p90 | behaves as back rise (δ > +2.5) |
|---|---|---|---|---|---|---|---|
| explicit "front rise" | 1,015 | −1.00 | 0.00 | **+0.75** | +1.57 | +2.50 | 9.7% |
| bare "rise" | 526 | −0.50 | 0.00 | **+1.00** | +1.50 | +2.73 | 10.5% |
| "back rise", no front alongside | 3 | — | — | +2.50 | — | — | too thin to report |

**Where the diagnostic legitimately fails.** A drop-crotch garment hangs its crotch below the side-seam line, so `rise + inseam` genuinely exceeds outseam. A failing listing is therefore **not** proof of a back rise — it may be a real front rise on a dropped crotch. The test rules *out* front rise; it does not by itself distinguish back rise from drop crotch.

---

## 3. THE ARITHMETIC TABLE

### 3a. Brand and retailer charts (each read 2026-08-02)

These decide the question for woven workwear shorts and trousers. Charts publishing **front and back as separate labelled columns** need no diagnostic — the reference point is stated.

| source | garment | size | waist | rise as published | inseam | outseam | out−ins | proves |
|---|---|---|---|---|---|---|---|---|
| [Shopbop](https://www.shopbop.com/mount-utility-shorts-our-legacy/vp/v=1/1551945248.htm) | Our Legacy Mount Utility Short 9.5" | 48 | — | Rise **29 cm / 11.5 in** (bare) | 24 cm / 9.5 in | 20.75 in / 53 cm | 29 cm | **FRONT** — exact in cm, +0.25 in in inches. A bare "Rise" on a retailer chart resolves to front. |
| [Poler JP](https://polerstuff.jp/products/253mcv0150) | Poler × adress BAGGY SHORTS | S/M/L/XL | 76-84 / 79-88 / 83-92 / 87-96 | 前股上 (front) **26 / 27 / 28 / 29 cm**<br>後股上 (back) **38 / 39 / 40 / 41 cm** | 19 / 20.5 / 22 / 23.5 | not published | — | Both labelled. Differential **12.0 cm at every size**. **40 cm is the BACK rise at size L; the front is 28 cm.** |
| [Carhartt WIP](https://carhartt-wip.com.sg/products/landon-short) | Landon Short, loose fit, regular waist | W28/30/32/34 | ½ waist 39.4 / 42.0 / 44.5 / 47.0 | Front **30.94 / 32.22 / 33.5 / 34.78 cm**<br>Back **43.3 / 44.4 / 45.5 / 46.6 cm** | 26 / 26 / 27 / 27 | not published | — | Both labelled. Differential **12.0 cm**. Front at W32 = **33.5 cm / 13.19 in**. |
| [Stüssy EU](https://eu.stussy.com/en-de/products/112327-washed-canvas-work-short-black) | Washed Canvas Work Short (baggy, 12.5 oz) | 26→38 | 15.3→20.8 | **FRONT RISE (INCL. WAISTBAND)** 12.8 / 13 / 13.5 / **14** / 14.5 / 15 / 15.5 in | 10 / 10.1 / 10.6 / 11 / 11.3 / 11.4 / 11.5 | not published | — | Column explicitly labelled front. Size 32 = **14.0 in / 35.6 cm**. Never reaches 40 cm at M. |
| [Kapital](https://www.kapital-webshop.jp/item/K2505SP220.html) | 11.5 oz Denim Easy Short, K2505SP220 | 1/2/3/4 | 70-82 / 74-86 / 78-90 / 82-94 | 股上 (bare) **34 / 38 / 39 / 40 cm** | 16 / 17.5 / 18 / 18.5 | not published | — | Bare 股上, untestable alone → adjudicated below. |
| [Standard & Strange](https://standardandstrange.com/products/cotton-linen-siam-stripe-easy-shorts-light-khaki) | Kapital Cotton Linen SIAM Stripe EASY Short | 1/2/3/4 | 24-30 / 26-32 / 28-34.5 / 29-36 | Front **14 / 15 / 15.75 / 16.5 in**<br>Back **17 / 17.5 / 18 / 18.5 in** | 6.5 / 7 / 7 / 7.5 | not published | — | Both labelled, garments physically measured. Differential **3.0 / 2.5 / 2.25 / 2.0 in**. |
| [Standard & Strange](https://standardandstrange.com/products/8oz-denim-folk-dojo-easy-shorts-dark) | Kapital 8 oz Denim FOLK-DOJO EASY Short | 1/2/3/4 | 25.5-32.5 / 27-34.5 / 29-36 / 30-38 | Front **13.75 / 15 / 15.875 / 16.25 in**<br>Back **16.25 / 17.25 / 18 / 18.75 in** | 5.75 / 6.75 / 6.75 / 6.75 | not published | — | Differential **2.5 / 2.25 / 2.125 / 2.5 in**. |
| [Blue in Green](https://www.blueingreensoho.com/products/combed-burberry-easy-shorts-mint) | Kapital Combed Burberry EASY Short | 2/3/4 | 28-32 / 30-33 / 31-34.5 | Front **17 / 16.5 / 16.5 in**<br>Back **17 / 17 / 16.5 in** | 6 / 6.5 / 6.5 | not published | — | Differential **0 / 0.5 / 0 in** — a drawcord casing barely differentiates. |
| [Glasswing](https://glasswingshop.com/products/kapital-tugihagi-easy-short-pants-navy) | Kapital TUGIHAGI EASY Short | 1/2/3/4 | 27.6-36.2 → 32.3-40.2 | Rise (bare) **13.4 / 15.0 / 15.4 / 15.7 in** | 6.3 / 6.9 / 7.1 / 7.3 | not published | — | Bare rise, magnitude consistent with the S&S front-rise band for the same class. |
| [Norwood](https://norwoodshop.ca/products/stussy-canvas-work-pant-salmon-116496-salm) | Stüssy Work Pant Canvas 116496 | 28→38 | 78.7→104 cm | **FRONT RISE (INCL. WAISTBAND)** 31.1 / 31.8 / 32.4 / 33 / **33.7** / 34.3 / 34.9 / 36.2 / 37.5 cm | 76.2→78.7 cm | not published | — | Trouser anchor. Size 32 = **33.7 cm / 13.27 in**. ⚠ conflicts with two lower-trust sources — see §5. |
| [Uniqlo](https://faq.uniqlo.com/articles/FAQ/100004162) | POM definition, not a garment | — | — | 股上 =「前のベルト中央上端からわたり幅の線までの最短距離」— shortest distance from the top edge of the **centre-front** waistband to the わたり (thigh-width) line | — | — | — | **Japanese bare 股上 is defined as a FRONT measurement, waistband included.** |
| [Standard & Strange](https://standardandstrange.com/pages/how-we-measure) | POM definition, not a garment | — | — | Front rise = top of front waistband → crotch seam intersection, laid flat face-up. Back rise = same, face-down, from the back waistband. | — | — | — | The clearest published POM found. **Rise includes the waistband.** |

#### The Kapital adjudication

Kapital publishes a single unlabelled 股上 column (34 / 38 / 39 / 40 cm at sizes 1–4). One possible reading is that it is a *back* rise, because 38–41 cm sits inside Poler's published 後股上 band. That cross-brand inference is **wrong**. Three independent retailers who physically measured Kapital easy shorts front *and* back settle it:

| size | Kapital 股上 | S&S front rise (SIAM) | S&S back rise (SIAM) | 股上 vs front | 股上 vs back |
|---|---|---|---|---|---|
| 1 | 34 cm | 14 in = 35.6 cm | 17 in = 43.2 cm | −1.6 cm | −9.2 cm |
| 2 | 38 cm | 15 in = 38.1 cm | 17.5 in = 44.5 cm | **−0.1 cm** | −6.5 cm |
| 3 | 39 cm | 15.75 in = 40.0 cm | 18 in = 45.7 cm | **−1.0 cm** | −6.7 cm |
| 4 | 40 cm | 16.5 in = 41.9 cm | 18.5 in = 47.0 cm | −1.9 cm | −7.0 cm |

Kapital's 股上 tracks the independently measured **front** rise to within 0.1–1.9 cm at every size and sits 6.5–9.2 cm below the back rise. With Uniqlo's published definition of 股上 as a centre-front measurement, this is settled: **bare 股上 = front rise.** Kapital genuinely publishes a **40 cm front rise** on a short.

*Caveat: the S&S chart is the SIAM Stripe easy short, not the 11.5 oz denim easy short. Same size run, near-identical inseam progression (6.5/7/7/7.5 in = 16.5/17.8/17.8/19.1 cm against Kapital's 16/17.5/18/18.5 cm), same elastic pull-on architecture — the comparison is sound, but it is cross-style, not same-style.*

#### And yet Poler is also real

Poler publishes 前股上 27 cm against 後股上 39 cm at size M. Both charts are honest. They describe genuinely different garments: Poler is a two-tuck fixed-waist golf short with a conventional crotch and a deep back rise for the address position; Kapital is an elastic pull-on with a very deep crotch. **The number 40 cm is Poler's back rise and Kapital's front rise simultaneously.** That is precisely why a bare rise figure lifted off a chart, with no diagnostic and no architecture attached, is worthless.

### 3b. Corpus, shorts — all 253 rows, aggregated by what each proves

Filter: parsed rise+inseam+outseam triple, **inseam ≤ 12 in and outseam ≤ 26 in**. The outseam ceiling matters — without it, 31 below-knee and mis-parsed trouser rows leak in, and they are exactly the rows that inflate the top of the distribution (§5). All values **inches**. `delta = rise − (outseam − inseam)`.

| proves | rows | of which labelled `front` / bare | rise p25 / median / p75 | delta p25 / median / p75 |
|---|---|---|---|---|
| **FRONT** | 166 | 114 / 52 | 11.02 / 11.81 / 13.00 | +0.00 / +0.50 / +1.00 |
| front, loose | 47 | 27 / 20 | 12.79 / 13.50 / 14.00 | +1.76 / +2.00 / +2.38 |
| back/total | 24 | 9 / 15 | 12.38 / 13.90 / 14.68 | +2.98 / +3.15 / +3.50 |
| PARSE SUSPECT | 8 | 4 / 4 | 10.75 / 11.02 / 13.00 | +2.62 / +5.51 / +6.38 |
| PARSE SUSPECT (sub-7 in) | 8 | 6 / 2 | 5.12 / 5.31 / 5.51 | +0.00 / +0.10 / +0.25 |
| **all** | **253** | 160 / 93 | 11.02 / 12.01 / 13.50 | +0.20 / +1.00 / +1.77 |

The 253 rows span 29 brands (largest groups: Bape 100, Nike 43, Adidas 26, Comme des Garcons 19, Rick Owens 15); inseam runs 2.00–12.00 in (median 8.07) and outseam 9.50–25.59 in (median 19.49). The table is aggregated: individual listing ids, URLs and seller-written titles are not reproduced here. Every row is reproducible from the corpus with the script in §7.

**Note on the eight sub-7 in rows (last class in the table).** Their rise and their `outseam − inseam` agree exactly, so they pass the diagnostic, but a 4.7–5.9 in rise on a garment with a 10–12 in inseam is not a real bottom — the parser has captured a knee or leg-opening measurement as "inseam". Applying a 7 in minimum-rise floor drops all eight and moves the shorts median from **11.61 to 11.81 in**; p75, p90 and p95 do not move at all, and the trouser figures do not move. They are left in the table rather than silently deleted, and §4 reports the range.

### 3c. Corpus, trousers — summarised, not printed

The 1,260 trouser rows are not printed; at that length the table stops being checkable. They are fully reproducible from §7, and their distribution is in §4a. They carry the paired front/back test (96 of the 105 paired listings are trousers) and the differential in §4d.

---

## 4. THE NORMAL RANGE, AND WHERE HIGH RISE BEGINS

All figures **front rise, measured flat, waistband included**, from the corpus listings whose quoted rise passes the diagnostic (\|delta\| ≤ 1.5 in).

### 4a. Trousers — n = 886

| percentile | in | cm |
|---|---|---|
| p25 | 10.00 | 25.4 |
| **median** | **11.00** | **27.9** |
| p75 | 12.00 | 30.5 |
| p90 | 13.00 | 33.0 |
| p95 | 14.00 | 35.6 |

Reach 15.75 in / 40 cm: **13 of 886 = 1.5%**.

### 4b. Shorts — n = 174

| percentile | in | cm |
|---|---|---|
| p25 | 11.00 | 27.9 |
| **median** | **11.61 – 11.81** | **29.5 – 30.0** |
| p75 | 13.00 | 33.0 |
| p90 | 13.78 | 35.0 |
| p95 | 14.17 | 36.0 |

The median is given as a range because it is the one figure sensitive to the sub-7 in parse artifacts (§3b); every other percentile is stable.

Reach 15.75 in / 40 cm: **2 of 174 = 1.1%** — both BAPE oversized sweat shorts at 15.94 in / 40.5 cm. Excluding drop-crotch names entirely (n = 173), p99 = 15.26 in / 38.8 cm.

**Shorts run ~0.6–0.8 in higher than trousers at the same percentile.** The crotch must clear a short leg, so the rise carries proportionally more of the garment's length.

### 4c. Where high rise begins

| band | trousers (M / W32) | shorts (M / W32) |
|---|---|---|
| low | ≤ 10.00 in / 25.4 cm | ≤ 11.00 in / 27.9 cm |
| mid / regular | 10.25–12.00 in / 26–30.5 cm | 11.25–13.00 in / 28.5–33 cm |
| **high** | **≥ 12.00 in / 30.5 cm** | **≥ 13.00 in / 33.0 cm** |
| very high | ≥ 13.00 in / 33.0 cm | ≥ 13.78 in / 35.0 cm |
| extreme | ≥ 14.00 in / 35.6 cm | ≥ 14.17 in / 36.0 cm |

The shorts threshold has an independent confirmation: **13.00 in / 33.0 cm is corpus p75, and Carhartt WIP's Landon Short — which the brand itself calls "loose fit" — measures 33.5 cm front rise at W32.** The percentile and the brand's own word for the garment agree.

### 4d. Back-minus-front differential — do not use one number

This splits hard by **waistband architecture**. Averaging the three bands would produce a figure describing no real garment:

| architecture | differential | evidence |
|---|---|---|
| drawcord / elastic pull-on | **0 – 3.0 in** (0–7.6 cm) | Kapital Combed Burberry 0–0.5 in; S&S SIAM 2.0–3.0 in; S&S FOLK-DOJO 2.1–2.5 in |
| corpus paired listings, mostly tapered & athletic | **3.50 in** median (p25 2.00, p75 4.50, p90 5.50), n = 105 | corpus, §2 |
| fixed waist + seat yoke, woven, baggy | **4.72 in** (12.0 cm), flat across the size run | Carhartt WIP Landon **and** Poler × adress, independently, both exactly 12.0 cm |

A 3.50 in differential is exactly the corpus paired median — but that population is dominated by tapered and athletic trousers, not yoked woven shorts. It is the right number for the wrong garment.

---

## 5. DOES A 40 cm FRONT RISE OCCUR IN THE MARKET?

**Yes, on one architecture. It is not a market norm.**

**It exists and is published.** A 40 cm front rise on a short is documented. Kapital's easy shorts reach 40.0 cm at size 3 and 41.9 cm at size 4 on a chart where an independent retailer measured front and back separately (§3a). Blue in Green measured another Kapital easy short at 41.9–43.2 cm front. Two BAPE oversized sweat shorts in the corpus pass the diagnostic at 40.5 cm. **The number is not impossible and it is not a unit error.**

**Three checks bound the claim.**

1. **A derived outseam is not evidence.** Writing 40 + 15 = 55 or 40 + 33 = 73 restates the diagnostic's own identity as an assumption, so such an outseam cannot contradict the rise: it carries zero independent information. It is also geometrically short: the true relation carries a curve allowance, `front rise ≈ (outseam − inseam) + ~0.9 in`, so those outseams are ~2 cm short even as estimates.
2. **The Stüssy work short does not reach it at size M.** Stüssy's own chart caps the Washed Canvas Work Short at **14.0 in / 35.6 cm at size 32**, reaching 15.5 in / 39.4 cm only at size **38**. It never reaches 40 cm at M: the chart's ceiling at that size is 1.75 in below the figure.
3. **The Rick Owens rows at that rise are not shorts.** Two rows (Basket Swingers 41.0 cm, Ams 39.0 cm) have **67 cm outseams** — below-knee garments, not above-knee shorts. Every other Rick Owens piece at that rise is a Pod, Bela or Vicious drop crotch. Tightening the shorts filter to outseam ≤ 26 in removes exactly these rows, and the shorts p95 falls from 15.33 in to **14.17 in**. A 40 cm reading in the unfiltered population rests on rows a correct shorts filter removes.

**One labelled comparable points the other way.** Poler publishes 前股上 28 cm against 後股上 **40 cm** on a baggy short at size L. On the one directly comparable garment class that labels both columns, 40 cm *is* the back rise and the front is 28 cm.

**So: 40 cm is a real front rise on exactly one architecture — the Japanese elastic pull-on easy short, with a 117 cm hip, an 18.5 cm inseam and a 2–3 in front/back differential. It is 1.1% of the corpus shorts population. It is not a market norm.**

**Market observation:** published woven work-short charts (Carhartt, Stüssy) sit at about 13.25–13.50 in (33.7–34.3 cm) front rise at size M, in the top quartile of the corpus shorts distribution and well below the 15.75 in / 40 cm that only one pull-on architecture reaches.

---

## 6. NOT VERIFIED — open conflicts, listed rather than averaged

1. **Stüssy Work Pant Canvas, size 32 front rise: 33.7 vs 31.8 vs 30.5 cm.** [Norwood](https://norwoodshop.ca/products/stussy-canvas-work-pant-salmon-116496-salm) publishes 33.7 cm for style 116496. Two other sources publish 31.8 cm and 30.5 cm — but one (`stussys-uk.com`) is an outlet-reseller domain of low trust, and the other (smoothitalia) is a **different style number**, 116558 Dyed Canvas Work Pant, with a different waist run entirely. Unresolved; do not average the three.
2. **Needles H.D. Track Pant 股上 = 42 cm against an outseam−inseam of 34–36 cm.** An earlier reading found this +6 to +8 cm gap in two independent sources and concluded Japanese 股上 is not front-rise-equivalent. That now conflicts with Uniqlo's published definition and with the Kapital cross-check, both of which say 股上 *is* front. Not re-verified as of 2026-08-02. The likely explanation is a deep/curved crotch where the diagnostic legitimately fails — but that is a hypothesis, not a finding. Do not use Needles 股上 figures for grading until resolved.
3. **Front/back differential for a yoked woven short: 3.50 in (corpus paired, n=105) vs 4.72 in (Carhartt and Poler, both exactly 12.0 cm).** Not reconciled. 4.50 in is defensible for a yoked woven short on architectural grounds — the corpus paired population is mostly tapered and athletic trousers — but this is a judgment about which population applies, not a measurement.
4. **Shorts paired front+back in the corpus: n = 9.** Far too thin to carry any conclusion. Median differential +2.00 in, range +0.50 to +9.30. Reported for completeness only; the §4d bands come from the brand charts, not from this.
5. **ASTM D5219 / ISO 8559 / ISO 3635 were not read for this study.** Earlier notes reported these are *body*-dimension standards that do not define a garment front rise, and that no ASTM or ISO garment-POM standard for rise exists. Plausible and consistent with everything else here, but carried forward **unverified**.
6. **Verified negative: military specifications do not define rise.** Every US trouser and shorts specification indexed in `docs/specs/INDEX.md` (text regenerated locally with `scripts/fetch_specs.py`) — MIL-DTL-43455K, MIL-T-44047E, MIL-C-44048F/G, MIL-DTL-44048H, A-A-55297, GL-PD-07-13A, GL-PD-10-02C, GL-PD-14-04A, GL-PD-15-04G — contains **zero occurrences of the word "rise"**. DA-PAM 670-1's two hits are fit guidance (*"The rise should fit without looseness or constriction"*), not a POM; UK-SC-4440's two hits are the idiom "give rise to". **No military standard available to this project defines front rise.**
7. **No POM methodology is published by SSENSE, MR PORTER or END.** Carried forward from earlier notes, not re-verified — and not needed, since Standard & Strange and Uniqlo both publish theirs.
8. **Brand field in the corpus is unreliable.** Collaborations file under the wrong house (Rick Owens appears under Champion, Moncler and Nike in the underlying rows), and an earlier check found six of seven "Engineered Garments" rows were actually Levi's Engineered, PPFM, Edwin and Wild Khakis — the tag matches the word "Engineered". Brand-level counts in §3b are not reliable brand attributions.
9. **Corpus shorts are 51% BAPE** (89 of 174 diagnostic-passing rows), plus Nike 21 and Adidas 15. The distribution in §4b is substantially "what BAPE oversized sweat shorts measure". **Kapital, Stüssy, Our Legacy, Carhartt, Patagonia and Poler have zero rows each** with a full measurement triple. The corpus cannot speak to the woven workwear short at all. This is why §3a carries the workwear answer and §4b only frames it.
10. **Unit inference.** Explicit unit tokens were used where present; otherwise an outseam above 34 was read as cm. This misclassifies rare unusually-long shorts and unusually-short trousers.
11. **Tolerance is a judgment call.** \|delta\| ≤ 1.5 in was used as "means front rise". Tightening to 1.0 in or loosening to 2.5 in moves the pass rates materially. Because the offset is systematically positive (+0.75 to +1.00 in median), a band of −1.0 to +2.5 in would be more physically honest and would raise the front-rise share above the figures quoted here. The *comparison between labels* in §1 is unaffected — both populations shift together, which is why the verdict rests on that comparison and not on any single threshold.

---

## 7. REPRODUCE

The extraction script is committed at `scripts/rise_diagnostic.py`. It pulls every listing whose description mentions rise + inseam + an outseam term, parses the triple, resolves units per listing, applies the sanity bounds in §3b, and prints the tables in §2, §4a and §4b.

```
# DATABASE_URL must point at the corpus (see .env.example)
uv run python scripts/rise_diagnostic.py
```

The join must be ILIKE-filtered in the database — the unfiltered `listing_snapshots ⋈ resale_listings` join times out.

---

## Sources

- [Standard & Strange — How We Measure](https://standardandstrange.com/pages/how-we-measure) — the clearest published front/back rise POM found
- [Uniqlo — 商品サイズ・ヌード寸法の測り方](https://faq.uniqlo.com/articles/FAQ/100004162) — defines 股上 as a centre-front measurement
- [Poler × adress BAGGY SHORTS](https://polerstuff.jp/products/253mcv0150) — 前股上 / 後股上 published separately
- [Carhartt WIP Landon Short](https://carhartt-wip.com.sg/products/landon-short) — front and back rise published separately
- [Stüssy Washed Canvas Work Short](https://eu.stussy.com/en-de/products/112327-washed-canvas-work-short-black) — "FRONT RISE (INCL. WAISTBAND)"
- [Stüssy Work Pant Canvas via Norwood](https://norwoodshop.ca/products/stussy-canvas-work-pant-salmon-116496-salm) — trouser anchor
- [Kapital 11.5oz Denim Easy Short K2505SP220](https://www.kapital-webshop.jp/item/K2505SP220.html) — the unlabelled 股上 column
- [Standard & Strange — Kapital SIAM Stripe Easy Shorts](https://standardandstrange.com/products/cotton-linen-siam-stripe-easy-shorts-light-khaki) — the front/back measurement that adjudicates Kapital
- [Standard & Strange — Kapital FOLK-DOJO Easy Shorts](https://standardandstrange.com/products/8oz-denim-folk-dojo-easy-shorts-dark)
- [Blue in Green — Kapital Combed Burberry Easy Shorts](https://www.blueingreensoho.com/products/combed-burberry-easy-shorts-mint)
- [Glasswing — Kapital TUGIHAGI Easy Short](https://glasswingshop.com/products/kapital-tugihagi-easy-short-pants-navy)
- [Shopbop — Our Legacy Mount Utility Shorts 9.5"](https://www.shopbop.com/mount-utility-shorts-our-legacy/vp/v=1/1551945248.htm) — rise + inseam + outseam on one retailer chart
- FMI corpus (PostgreSQL): `resale_listings.description`, source Grailed, 2,563,619 listings
