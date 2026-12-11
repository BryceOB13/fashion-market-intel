# Research Synthesis: From 30 Sources to the FMI Feature Map

*How two research sweeps (11 lenses, 55 verified candidates, 30 selected)
become a feature map for fashion-market-intel. Written 2026-07-31.
Companion to `PROJECT_HISTORY.md`.*

*Status: this is a design-research document. Each "Feature" below is a
proposal traced to its sources, not a claim that it is implemented. What is
built is listed in the README and in `src/fmi/analytics/`.*

The organizing idea: FMI should think on three levels at once —

- **like a creative director** (why does a piece matter? what kind of value
  does it hold?),
- **like a trend forecaster** (where is this signal in its lifecycle, and
  who should act on it now?),
- **like a quant** (what curve is this, what null model does it depart
  from, what does the fit predict?).

Each feature below names the sources it is pulled from. Full source table
with URLs at the end.

---

## Part I — The interpretive frame (the fashion-consultant layer)

Metrics without a theory of value read the market wrong. Five visionaries
supply the theory, and each one converts into something computable.

### 1. Three value classes, not one "price"

- **Hype value** (surface momentum). Raf Simons's distinction: images
  "consumed at a glance" versus images that "force investigation." Fast
  rise, fast decay, driven by broadcast velocity.
- **Archive value** (investigation value). The Raf-archive pattern: slow
  discovery curves, scarcity plus depth compounding for decades.
- **Radical-newness value.** Rei Kawakubo's thesis: pieces born from
  constraint-generated newness ("nothing that already exists helps me")
  don't trend-decay, because their value source is *not existing before*,
  not cultural momentum. Prediction: CDG/Junya sold-price floors **ratchet**
  rather than cycle.

**Feature: value-class tagging.** Classify every brand × category cell (and
eventually every style-code cluster) by its price-curve morphology: decay
half-life after peak, floor behavior (ratchet vs cycle), and volume-price
correlation. Three classes → three different "what is this worth" models.
*(Sources: Simons/032c, Kawakubo/System, Marx interview.)*

### 2. The 3% rule as a pricing signal

Virgil Abloh's operating system, in his own words: edit a readymade 3% from
its source — the edit *is* the creative act (AF1 + zip tie). His thesis
predicts value concentrates in **minimal, legible edits of canonical base
products**, and that collabs act as repricing events for the base object.

**Feature: collab/edit-event repricing.** Track base products (AF1, Jordan
1, monogram canvas) as clusters; when a collab drops, measure the premium
propagation from the edited version to the base and to sibling colorways.
Testable claim: small-delta edits on iconic bases hold heat longer than
from-scratch designs. *(Source: Abloh Harvard GSD lecture.)*

### 3. Archetype elevation as a leading indicator

Demna's method is archetype-first: take an everyday garment (hoodie,
trench, dad sneaker) and promote it up-tier. Balenciaga/Vetements premiums
concentrate exactly where that promotion happened.

**Feature: archetype-promotion detector.** Maintain archetype categories
per brand; flag when a brand's ask distribution for a basic archetype
migrates up-tier (runway elevation, couture-ization). Treat the flag as a
leading indicator of resale heat in that archetype. *(Source: Demna/System.)*

### 4. Momentum vs scarcity are different assets

Kanye's Oxford lecture is the proof case that cultural momentum and
scarcity premium **diverge**: Yeezy shipped at adidas scale (huge supply)
yet held cultural weight, with scarcity value migrating to early/OG
editions.

**Feature: split the heat signal.** Report cultural momentum (volume,
velocity, breadth of adoption) and scarcity premium (price over comparable,
supply thinness) as separate axes. Democratization events (mass GRs, price
drops) are heat-*spreaders* on one axis even as they compress the other.
*(Sources: Kanye/Oxford, ThredUp supply-constraint thesis.)*

### 5. The luxury-strategy switch

Kapferer's anti-laws: luxury inverts normal economics — price rises
*increase* desirability, demand is deliberately unmet, discounting is
brand damage. This flips default analytics instincts: for a
luxury-strategy brand, rising asks with steady sell-through = strategy
working; discount-driven volume = red flag, not health.

**Feature: regime classifier before comparison.** Classify each of the 608
brands as luxury-strategy vs fashion/premium-strategy using observables
(ask trajectory, discount share of sales from snapshot history, supply
growth), and interpret every other metric conditional on regime — because
the two regimes have *opposite* price-demand relationships.
*(Source: Kapferer & Bastien anti-laws.)*

---

## Part II — The measurement layer (buildable on data already in the corpus)

### 6. The Grailed Brand Heat Index

The Lyst Index rebuild (2026) is the public blueprint — and its failure
mode is the lesson: a heat metric built on one signal family produced
Saint Laurent #1 while its sales fell. Triangulate or die. FMI mirrors all
three dimensions with owned data:

| Lyst dimension | Grailed-native analog |
|---|---|
| Demand (search velocity, sell-out speed, full-price sell-through) | sold velocity, time-to-sale, **sales without prior price cuts** (snapshot history makes this computable), heat concentration in a brand's top clusters |
| Desire (UGC volume/sentiment, editorial) | ask-price momentum, premium-over-sold, likes/comments velocity per listing |
| Discovery (net-new shoppers, adjacency) | first-time sellers/buyers of a brand, cross-category adoption breadth |

Copied design decisions: **exclude discount-driven activity from heat**,
recency-weight, reward sustained attention over one-quarter spikes.
*(Sources: Lyst Q1-26 methodology + WWD teardown, WatchCharts.)*

### 7. Honest liquidity: never report days-to-sell alone

Real-estate liquidity theory: time-on-market and price dispersion are the
quantity and price sides of one system — either alone misleads. A brand
that sells fast at wildly dispersed prices is not "liquid" like one that
sells fast at tight prices.

**Feature: liquidity pairs.** Every liquidity readout is (days-to-sell,
within-cluster price dispersion) jointly, per brand/condition/cluster.
Add Subdial's practitioner rule: sale-time and discount-from-ask are
inversely correlated and non-linear — fit that curve per brand and use it
to calibrate ask-to-expected-price. *(Sources: Jiang/Kotova/Zhang, Subdial/
WatchPro, WatchCharts sold-with-ask-fallback estimator.)*

### 8. Sell-through as a Phillips curve, not a demand gauge

Art-auction theory: sale rates are driven by *unexpected price movements*,
not price levels — unsold inventory is reserve-price behavior. Falling
sell-through in a brand means the market moved below sellers' anchored
expectations, not simply "low demand."

**Feature: expectation-gap metric.** Per brand: the gap between the ask
distribution of *stale* listings and the sold distribution of recent
sales. A widening gap predicts markdown waves; the ask side is seller
psychology, the sold side is the market. *(Sources: Ashenfelter & Graddy,
Einav et al.)*

### 9. Demand curves from matched listings

The AEJ-Micro design maps one-to-one onto FMI data: same seller + same
product cluster + price variation across snapshots/relistings →
fixed-effects estimates of **price vs probability-of-sale**. The honesty
benchmark from the paper: identical items from the same seller show
10–15% price dispersion — no "market price" claim should pretend to be
tighter than that.

**Feature: per-cluster demand curves + the discount ladder.** Ask-vs-sold
gap distributions by brand/category/price tier, benchmarked against the
public NBER eBay Best Offer dataset (98M listings, the definitive
offer-mechanic study — Grailed's mechanic). *(Sources: Einav et al.,
Backus et al./NBER.)*

---

## Part III — The mathematical engine (trend curves and diffusion diagnostics)

### 10. Curve-shape as lifecycle verdict

Fit two-parameter lifetime models (Weibull, Gompertz, Fréchet) to each
brand's and cluster's volume series. The shape parameter *is* the verdict:
Weibull/Gompertz (short tail) = fad that fully dies; Fréchet (long right
tail) = decays into permanent canon with residual value. Because these are
hazard models, a partial curve yields **peak-time and time-remaining
estimates before the peak is observed** — the predictive output the user
actually wants. *(Source: Bauckhage et al. on meme/fad dynamics.)*

### 11. Event detection with statistical honesty

GeoStyle's recipe, directly liftable and GPU-free: fit trend + seasonal
sinusoid per series, then a one-tailed binomial test per week against the
fitted curve; grouped outliers = dateable events. Collabs, co-signs, and
drops become *detected* events instead of anecdotes.

**Feature: the brand-heat event log.** Every statistically significant
deviation, timestamped and classified (one-off vs annual). This is the
substrate for all event studies (Part V). *(Source: GeoStyle/ICCV 2019.)*

### 12. Which taste mechanism is this category running on?

The deepest analytical idea in either sweep. Compute the **turnover
profile** z(y) — how many new entrants appear in the top-y brand ranking
per time step — and compare against the neutral random-copying null
(z ≈ y·√μ). The deformation is diagnostic:

- Concave (frozen top, churning tail) → conformist/winner-take-all: a
  consolidating market where incumbents are safe.
- Excess turnover at small y → anti-conformist/novelty-seeking: being
  popular is itself a liability — the "it's over once everyone has it"
  regime.

Add the companion one-query test: regress each brand's rise rate against
its fall rate. The fashion-cycles result (validated on 80 years of names
and dog breeds) is **fast up implies fast down** — a brand's ascent slope
predicts its half-life. *(Sources: Acerbi & Bentley 2014, Acerbi/Ghirlanda/
Enquist 2012.)*

### 13. Contagion signatures per brand

Fit SIR epidemic models to weekly listing-creation and sale curves,
yielding a five-parameter heat signature per brand: R0 (contagiousness),
1/γ (how long desire lasts), r (growth), Z (final size), S0 (**addressable
audience, estimated from the curve rather than guessed**). Cluster brands
in that space to separate genuinely viral brands from slow-burn canon.
Guard against story-fitting with the paper's own protocol: SIR vs spline
vs spline-on-simulated-SIR. *(Source: Rosati et al., Proc. R. Soc. 2021.)*

### 14. Simple vs complex contagion — and the seller graph

Centola & Macy's threshold result: costly/risky adoption (avant-garde
fashion is their named example) spreads through *wide bridges* — multiple
parallel ties across a social boundary — and long weak ties actively
impede it. This explains FMI's most valuable failure class: the brand
with high early velocity that never crosses over.

**Feature: co-listing network diagnostics.** The 84K-seller corpus gives
an observable network (which sellers list which brands together). Measure
bridge width between brand communities; classify each brand's adoption
curve as simple (smooth exponential) vs complex (clustered creep, sharp
local takeoff). Inverts the influencer heuristic: for complex contagion, a
dense subculture is a better launchpad than broad reach.
*(Source: Centola & Macy AJS 2007.)*

---

## Part IV — The prediction layer (the neural path, entered with discipline)

### 15. Representation first, deep models second

The founding paper's humbling result: per-style **exponential smoothing
beat the neural baselines**. The win came from the representation —
factorizing products into a mid-granularity style vocabulary (NMF), then
forecasting styles, not products. FMI's analog: forecast style-code
clusters and brand × attribute cells, never raw titles. Adopt its
trendy/classic/outdated dynamics taxonomy. *(Source: Fashion Forward/ICCV
2017.)*

### 16. Borrow strength through the taxonomy

KERN's two knowledge injections transfer directly: pull similarly-shaped
series together (triplet regularization), and message-pass over the
taxonomy so sparse series borrow from parents/siblings. Grailed's
brand → category → subcategory → attribute tree is a ready-made
affiliation graph, and 608 brands × categories ≈ the same scale as the
paper's benchmark. *(Source: KERN/ICMR 2020, code public.)*

### 17. Cold-start: pricing a listing with no history

GTM-Transformer's problem is exactly a fresh Grailed listing: predict the
sales/sell-through curve of a *new* product from attributes + an exogenous
popularity signal. Their headline finding sets FMI's horizon expectations:
the most predictive part of the trend signal sits **7–10 months before
release** — trend signals lead demand by roughly a season. Swap their
Google Trends input for FMI's own cross-brand demand signals. The 2025
PRISMA survey is the model-selection map (and flags diffusion-based
successors — MDiFF, Dif4FF — plus POP-style "manufactured past" retrieval,
which maps onto FMI's own sold archive). *(Sources: Skenderi et al.,
Avogaro et al. survey.)*

### 18. External signals: months of lead, bottom-up

The Wharton study (three retailers' real sales): social/search features
improve fashion demand forecasts 24–57%, and demand shifts are **bottom-up
consumer moves, not industry push** — the precise thesis a resale-market
product needs to be true. Sanctions a thin Google-SVI-per-brand feed as
the first exogenous feature — high value, near-zero cost, no mass API
spend. *(Source: Fu & Fisher, M&SOM 2023.)*

---

## Part V — Event studies (where the corpus becomes a news instrument)

### 19. Creative-director transitions

The quantified industry account: announcements move resale demand +400%
on average (Loewe +488%, Balenciaga +310%) — with **documented null cases**
(De Sarno's Gucci exit +2%) — through a three-stage pipeline: announcement
→ runway debut (+9–10%) → retail arrival.

**Feature: the designer-era table.** Maintain creative-director tenures
per brand; tag listings with their era (style-code dating helps); run
pre/post windows on asks, solds, and velocity around each stage. The
predecessor-era premium (Philo-era Céline outperforming her successor
label) becomes a computable, monitorable position. *(Source: Fashionista
2026 + TheRealReal/Fashionphile/Vestiaire data.)*

### 20. Screen-to-resale shocks

The Calvin Klein/"Love Story" case: +1,646% platform searches in a month,
with the non-obvious finding that viral demand concentrates in
**easy-entry archetypes** (slip dresses, basics) rather than grails.

**Feature: shock-response profiles.** For each detected cultural shock
(via the Part III event detector): lag to spike, magnitude by archetype
tier (entry vs grail), price elasticity, decay half-life. Different
restock/pricing implications for basics vs archive pieces. *(Sources: TZR/
Depop, Marx's dark-broadcaster model — look for broadcast shocks, not
epidemics.)*

### 21. Drop economics and strategic resellers

The Management Science structural model of Supreme-style drops quantifies
the primary/secondary feedback loop (resale-aware pricing: +8.8% firm
profit; reseller presence: −5.8%). FMI observes the loop from the
secondary side.

**Feature: reseller-behavior detection.** Identify accounts listing
immediately post-drop at markup; per-cluster premium-over-retail as a
function of stock-out speed; estimate how much value each drop transferred
to resellers. Ties into seller-concentration (Gini) work and the BCG
finding that US resellers are ~4× more likely to be professionalized.
*(Sources: Steele et al., BCG × Vestiaire, Resnick reputation experiment —
the 8.1% causal anchor for seller-standing price effects.)*

---

## Part VI — The forecaster's epistemology (how FMI should *speak*)

The trade-craft sources change the product's output format, not its math:

- **Freshness rule.** Trend bureaus discard signals older than six months.
  FMI trend outputs should carry signal-age and decay accordingly.
  *(Laghmari ethnography.)*
- **Signs + scenario, not dashboards.** What forecasters actually sell is
  a narrative built on dated evidence. FMI's headline outputs should be
  claims with receipts ("archetype X is migrating up-tier; here are the 40
  listings and the curve"), not metric walls. *(Laghmari, WGSN.)*
- **The convergence test.** WGSN validates a macro trend by cross-segment
  convergence. FMI's analog: a signal is macro when it moves across
  brands, price tiers, AND seller cohorts simultaneously; micro/fad
  otherwise. Add timing: not just "rising" but *where in the adoption
  curve and who should act*.
- **Amplification reflexivity.** Forecasters "press the gas" on real
  signals; a synchronized cross-brand onset may be a WGSN seed, not
  organic demand — detectable as suspicious simultaneity across unrelated
  brands. Frame outputs as *acceleration candidates*. *(Powers/Vox.)*
- **Outliers first, 20% threshold.** Edelkoort: exceptions foreshadow the
  future; ~20% adoption is the phase transition where emerging becomes
  established. FMI: weight anomalous early listings and early-adopter
  seller behavior above volume; flag the 20% crossing per cohort.
- **A ready-made validation bet.** Edelkoort claims streetwear collapsed
  (surplus hoodies/puffers/sneakers → moccasins, loafers, boots). This is
  directly testable in the corpus: hoodie/sneaker vs loafer/boot
  sell-through and price curves. If FMI's data could have caught what the
  most famous intuitive forecaster saw — and dated it — that is the
  calibration study.
- **Know the chain position.** 200 years of forecasting exists because
  production commits capital years before demand reveals itself. Fabric is
  decided 2–3 years out, silhouette 1–2; **resale reacts in weeks. FMI
  occupies the fastest-feedback tier of the entire fashion information
  chain** — that is the product's structural edge. *(Blaszczyk/Cambridge.)*
- **Trend-lag priors.** Resale trends lag peak editorial by ~18–30 months;
  revival waves peak at ~6/12/14 years. Early-career research — treat as
  priors to re-estimate on FMI's corpus, but the pipeline design (survival
  analysis on cluster lifetimes, lagged cosine similarity between
  editorial and listing text) is directly liftable. *(Prochnow 2025.)*

---

## Part VII — Sequencing

**Now (sold backfill complete, no new data needed):**
1. Ask-vs-sold gap + days-to-sell + liquidity pairs (Features 7–9)
2. Brand Heat Index v1 (Feature 6) with regime classifier (Feature 5)
3. Rise-vs-fall regression + turnover profiles (Feature 12) — one query each
4. Curve-shape classifier + event log (Features 10–11)

**Next (needs modest engineering):**
5. Designer-era table + event studies (Features 19–20)
6. Value-class tagging + archetype detector (Features 1, 3)
7. Seller co-listing network + reseller detection (Features 14, 21)
8. Google-SVI exogenous feed (Feature 18)

**Later (needs mature clusters + more history):**
9. Taxonomy-regularized forecasting, cold-start models (Features 15–17)
10. SIR signatures (Feature 13), collab repricing (Feature 2)

The dependency everything shares: **product identity.** Every feature
sharpens as clustering coverage grows — which is why the entity-resolution
sources (Shopify's precision-first staged clustering, WDC benchmark for
measurable F1, Ditto as the pair-verification layer, Coupang's
embedding+ANN scaling path) remain the highest-leverage engineering
investment in the codebase.

---

## Source table

### Sweep 1 — market analytics (selected)
| # | Source | Kind |
|---|---|---|
| 1 | Einav, Kuchler, Levin, Sundaresan — *Matched Listings*, AEJ Micro 2015 | paper |
| 2 | WatchCharts index methodology | methodology |
| 3 | Shopify Engineering — catalog clustering at billions scale, 2026 | engineering |
| 4 | ThredUp 2026 Resale Report | industry |
| 5 | Flipper Vantage + ChannelX analysis | published benchmark |
| 6 | NBER eBay Best Offer public dataset (Backus, Blake, Larsen, Tadelis, QJE 2020) | dataset |
| 7 | Jiang, Kotova, Zhang — *Liquidity in Residential Real Estate* | paper |
| 8 | Ashenfelter & Graddy — *Sale Rates and Price Movements in Art Auctions* | paper |
| 9 | Subdial/WatchPro — building the Bloomberg watch index | practitioner |
| 10 | BCG × Vestiaire — *Resale's Next Chapter*, 2025 | industry |
| 11 | Resnick et al. — *The Value of Reputation on eBay* | paper |
| 12 | WDC Products benchmark; Ditto (VLDB 2021); Papadakis blocking survey; Coupang dedup | ER stack |
| 13 | Ma & Treiber — *Hedonic Pricing in the Sneaker Resale Market* | paper |
| 14 | William Blair — *What's It Take?* take-rate study | methodology |
| 15 | McKinsey/BoF State of Fashion 2026 — Resale Sprint; Bain × Altagamma luxury study | industry |

### Sweep 2 — vision, forecasting, mathematics
| # | Source | Kind |
|---|---|---|
| 16 | Virgil Abloh — *Insert Complicated Title Here*, Harvard GSD | lecture |
| 17 | Raf Simons — 032c interview (via Vogue) | interview |
| 18 | Rei Kawakubo — System Magazine, with written statement | interview |
| 19 | Demna — System Magazine (Cathy Horyn) | interview |
| 20 | Kanye West — Oxford Guild lecture, full transcript (Vulture) | lecture |
| 21 | Laghmari — ethnography of Parisian trend bureaus | interview |
| 22 | WGSN — *Anatomy of a Trend* white paper | methodology |
| 23 | Devon Powers — *On Trend* (Vox interview) | critique |
| 24 | Blaszczyk — history of fashion forecasting (Cambridge, open access) | paper |
| 25 | Li Edelkoort — *Back to the Future* interview, 2024 | interview |
| 26 | Fashion Forward (ICCV 2017); GeoStyle (ICCV 2019); KERN (ICMR 2020); GTM-Transformer/VISUELLE; Avogaro 2025 survey | ML stack |
| 27 | Acerbi & Bentley 2014 (turnover profiles); Acerbi, Ghirlanda, Enquist 2012 (fashion cycles); Bauckhage 2013 (fad math); Rosati 2021 (SIR pop-culture); Centola & Macy 2007 (complex contagion) | math stack |
| 28 | Fu & Fisher — social media data in fashion forecasting, M&SOM 2023 | paper |
| 29 | Lyst Index Q1-26 methodology + WWD teardown; W. David Marx interview; CBK/Depop event case | heat/social |
| 30 | Kapferer anti-laws; Steele et al. drop economics; Fashionista designer-transition data; Prochnow trend-lag study | strategy stack |
