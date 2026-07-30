# Grailed public listing extractor

This is a Python/Selenium implementation for extracting one public Grailed
listing supplied by URL. It can also parse a manually saved HTML file.

The structure is informed by Albert Frantz's 2021 Medium article,
[*Web Scraping Sold Clothing on Grailed with Selenium*](https://medium.com/analytics-vidhya/web-scraping-sold-clothing-on-grailed-with-selenium-2514cbe6855e).
The article used Selenium to render Grailed, interact with sold/designer pages,
gather listing links, and then extract item-level fields. This package adopts
Selenium for rendering, but does not reproduce the article's bulk crawl of
thousands of designers: the input contract here is one listing URL.

It uses standard, transparent requests against public pages and stops on
access challenges. Authenticated sessions and private resources remain out
of scope.

## Install

Python 3.11+ and Chrome are required. Selenium Manager handles the compatible
driver in ordinary Selenium installations.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

## Extract a URL with Selenium

```bash
grailed-extract \
  --url "https://www.grailed.com/listings/<listing-id>-<slug>" \
  --out ./listing.json
```

The browser is headless, incognito, and logged out. It uses the ordinary browser
identity. The URL validator accepts only HTTPS `grailed.com/listings/{id}`
pages.

## Extract manually saved HTML

1. Open the public listing while logged out.
2. Save the rendered HTML, or copy the listing container's `outerHTML` together
   with any `application/ld+json` scripts.
3. Do not provide HAR files, cookies, authorization headers, local storage,
   account data, or session tokens.
4. Run:

```bash
grailed-extract \
  --html ./active-listing.html \
  --url "https://www.grailed.com/listings/<listing-id>-<slug>" \
  --out ./active-listing.json
```

`--url` is optional in saved-HTML mode if the file contains a canonical URL.

## Output contract

The JSON contains normalized listing data plus provenance for each extracted
field:

```json
{
  "field": "pricing.sold_price",
  "source_type": "visible_dom",
  "source_path": "html > body > main > dl > dd:nth-of-type(1)",
  "confidence": 0.86,
  "raw_value": "USD 800"
}
```

The extractor reads schema.org `Product`/`BreadcrumbList` JSON-LD first, then
uses visible labels and public metadata as fallbacks. Unknown values stay
`null` or `[]`; it does not invent seller metrics, views, watchers, offers,
collection, season, materials, exact `sold_at`, a precise city, or internal
feature flags.

## Test

The included fixtures are synthetic and test the extraction contract; they are
not copies of Grailed pages.

```bash
pytest
```

Limitation: the DOM rules are calibrated on synthetic fixtures. No current CSS
selector should be described as source-verified until it has been checked
against a current saved page.
