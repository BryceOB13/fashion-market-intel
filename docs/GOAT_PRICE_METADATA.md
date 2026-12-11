# GOAT price metadata contract

Reviewed 2026-08-04, the day before the variant route was calibrated. This note records what GOAT's product-page payload establishes, without promoting product metadata into market prices. Where it and [`SOURCE_STATUS.md`](SOURCE_STATUS.md) differ on the variant endpoint, the later calibration in `SOURCE_STATUS.md` governs; the one known difference is called out below.

## Contract summary

GOAT has four distinct concepts:

1. `productTemplate` retail/reference metadata.
2. Legacy or unverified product-level price summaries.
3. Variant-level live asks from `buy_bar_data`.
4. Buyer-offer bounds and capability flags.

None of these four is a realized sale, and no product-page field may populate `sold_price` or `sold_at`.

**Updated 2026-08-05.** The calibrated `buy_bar_data` response carries a fifth concept this review had not seen: a per-variant `lastSoldPriceCents`. That is a realized sale amount and is stored as `sold_price` on the variant row. GOAT publishes the amount and not the moment, so `sold_at` stays NULL and no snapshot is given `status='sold'` (`scripts/goat_variant_backfill.py`).

## Product-template field matrix

| Exact source path | Meaning established | Canonical treatment |
|---|---|---|
| `props.pageProps.productTemplate.specialDisplayPriceCents` | Retail/reference comparison benchmark | Preserve raw; never map to an ask |
| `props.pageProps.productTemplate.localizedSpecialDisplayPriceCents.{currency,amount,amountUsdCents}` | Localized representation of that benchmark | Preserve exact object and currency |
| `props.pageProps.productTemplate.lowestPriceCents` | Legacy/unverified product summary; used in tracking, not the buy bar | Preserve raw; flag if nonzero |
| `props.pageProps.productTemplate.newLowestPriceCents` | Legacy/unverified new-condition summary | Preserve raw; flag if nonzero |
| `props.pageProps.productTemplate.usedLowestPriceCents` | Legacy/unverified used-condition summary | Preserve raw; flag if nonzero |
| `props.pageProps.productTemplate.minimumOfferCents` | Minimum buyer-entered offer bound | Preserve raw; not a bid |
| `props.pageProps.productTemplate.maximumOfferCents` | Maximum buyer-entered offer bound | Preserve raw; not a bid |
| `props.pageProps.productTemplate.isOfferable` | Whether the user-offer workflow is enabled | Preserve raw; not evidence of an ask |
| `props.pageProps.productTemplate.{sellingCount,usedForSaleCount,withDefectForSaleCount}` | Product inventory summaries | Preserve raw; not variant offers |
| `props.pageProps.offers` | Page-level payload member; null on the page reviewed | Null does not prove no inventory |

The reference interpretation: this is the figure a listing price is compared against to decide whether an item is shown as under retail.

## Live variant ask contract

The public product page requests:

```text
/web-api/v1/product_variants/buy_bar_data
  ?productTemplateId=<id>
  &countryCode=<country>
```

Each variant carries `stockStatus`, `shoeCondition`, `boxCondition`, `sizeOption.value`, `lowestPriceCents.amount`, and `instantShipLowestPriceCents.amount`. The page presents separate best-price choices for new/good-box, instant ship, box issues, defects, and used inventory.


An intake row must therefore preserve product-template ID, variant identity, size, shoe condition, box condition, stock status, original currency/amount, instant-ship distinction, and `observed_at`. Money becomes `Decimal`; absent values remain `None`. A response must be captured verbatim before a parser is implemented.

## Evidence and limits

A product page's `__NEXT_DATA__` object does not contain a `buy_bar_data` response; the variant contract above describes the request the public product page makes for that data, and it was calibrated against a live response the following day, recorded in [`SOURCE_STATUS.md`](SOURCE_STATUS.md). The test fixture for the product-page adapter (`tests/fixtures/adapters/goat_product_next_data.html`) is synthetic and carries the same price-metadata keys.
