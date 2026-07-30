# Vocabulary sources: where trend language gets harvested

The lexicon never freezes. Three feeds keep it growing:

1. **vocab_scout.py** (automatic, every refresh): mines the archive itself for
   rising 2-3 word phrases the lexicon does not cover. Zero external deps.
2. **discover.py** (automatic): embedding clusters surface whole topics that
   have no name yet.
3. **Editorial harvest** (manual or agent-driven): read the sources below,
   collect candidate terms, then VALIDATE against the archive before adding:
   a term earns a lexicon slot only with real presence and growth. Dead
   editorial terms (checked 2026-07-09: puddle pants, tubular, moto boho,
   pedal pushers, carrot fit, cloque) stay out.

## Source list (refresh seasonally)

- Denim: refinery29.com/en-us/denim-trends-*, whowhatwear.com/fashion/denim/*,
  vogueadria.com, heddels.com (fabric/construction vocabulary)
- Runway/menswear: numero.com fashion-week recaps, wwd.com/menswear-news,
  highsnobiety.com/p/*trends*, stylearcade.com fashion-week trend reports
- Streetwear: complex.com/style, hypebeast.com, asphaltgold.com blog
- TikTok aesthetics: whowhatwear.com/fashion/trends/tiktok-fashion-trends-*,
  acloset.app core-trend dictionary, tiktok.com/discover/* pages
- Techniques/fabrics: heuritech.com/articles, wwd.com/fashion-news/textiles,
  deepwear.info/blog, gatasports.com manufacturing posts
- Sneakers/footwear: graziamagazine.com, hypebeast sneaker previews

## Promotion procedure

1. Probe candidates: era rates + growth (see the probe snippets in git log).
2. Add winners to pipeline.LEXICON with a context-tightened regex (e.g.
   "lantern" only near jeans/pants/leg/fit) and the right tier.
3. Re-run pull_gtrends.py (cached terms skip) and build_db.py.
4. The advisor, watchlist, charts, and correlations pick them up automatically.

Harvest log:
- 2026-07-09: added horseshoe/lantern/balloon/bubble hem/bermuda/capri/
  stacked/slouchy (silhouettes), french terry/enzyme wash (techniques),
  boucle (texture), leather jacket/faux fur (garments), fisherman/
  cottagecore/office siren/soft tailoring (aesthetics), square toe/kitten
  heel/horsebit loafer (footwear). Rejected: puddle, tubular, moto boho,
  officecore (as spelled), pedal pusher, drop crotch, carrot fit, cloque,
  sorbet, plaid (flat), gingham (flat), longline (flat).
