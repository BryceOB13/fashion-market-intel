# One product, two complementary engines

`fashion-market-intel` is the canonical repository. The Streetwear Trend
Detector is preserved under `packages/streetwear-trend-detector/` and feeds the
same analytical objective:

> Detect emerging fashion signals early, then verify them with point-in-time,
> attributable cultural and market evidence.

## Division of responsibility

| Surface | Owns |
| --- | --- |
| `src/fmi/` | Canonical schemas, provenance and access policy, marketplace capture, entity linking, point-in-time metrics, ranking, API/UI and orchestration |
| `packages/streetwear-trend-detector/` | Reddit archive methodology, Google Trends adoption labels, streetwear taxonomy, discovery/backtest notebooks and presentation outputs |
| `src/fmi/integrations/streetwear_detector.py` | The only configuration and health boundary between those surfaces |

FMI already reads the detector's owned Reddit Parquet archive through
`fmi.capture.imports.RedditLocalArchive`, and the hotness engine uses that
source for its chatter component. `fmi.capture.imports.GoogleTrendsLocalCache`
provides typed UTC global/regional adoption-label rows. The Dagster graph now
declares both inputs as explicit upstream assets.

## Code versus runtime data

The detector source is embedded in this repository. Its generated and
multi-gigabyte runtime data is deliberately not in Git:

- `data/subset/` — the owned Reddit archive;
- `cache/gtrends/` and `cache/gtrends_regions/` — cached adoption labels;
- generated DuckDB, Parquet, log, virtualenv and Colab bundle files.

By default FMI uses colocated package data when it exists, then falls back to
a sibling runtime folder. Point it elsewhere at any time:

```bash
export FMI_STREETWEAR_RUNTIME_DIR=/absolute/path/to/streetwear-runtime
```

Fine-grained overrides remain available:

```bash
export FMI_REDDIT_ARCHIVE_DIR=/absolute/path/to/data/subset
export FMI_GOOGLE_TRENDS_CACHE_DIR=/absolute/path/to/cache/gtrends
export FMI_GOOGLE_TRENDS_REGIONS_DIR=/absolute/path/to/cache/gtrends_regions
```

Check the complete boundary from one command:

```bash
fmi detector-status --strict
fmi detector-status --json
```

The status distinguishes discovered files from locally materialized files.
This matters on file systems that offload content: a placeholder has a
filename and logical size but cannot be queried until its bytes are present.
FMI's Reddit connector excludes those placeholders from DuckDB scans so the
available local subset remains usable, and the status output makes the coverage
gap explicit instead of silently claiming a complete archive.

## Unified execution

```mermaid
flowchart LR
    D["Embedded detector code"] --> R["Owned Reddit archive"]
    D --> G["Google Trends labels"]
    R --> C["FMI cultural observations"]
    G --> C
    H["Authorized/HITL market capture"] --> M["FMI market observations"]
    C --> E["Entity + term links"]
    M --> E
    E --> S["Point-in-time signals"]
    S --> K["Hotness, breakout, resurgence"]
    K --> A["API, UI, agent and notebooks"]
```

The root FMI environment runs the integration, analytics, service and
orchestration tests. The embedded detector retains its heavier Python 3.12
environment and can still be run independently when rebuilding its archive or
notebooks:

```bash
uv sync --project packages/streetwear-trend-detector
uv run --project packages/streetwear-trend-detector \
  python packages/streetwear-trend-detector/test_detector_fixture.py
```

This split avoids forcing the detector's notebook/ML dependency stack on every
FMI API or ingestion worker while preserving one source tree and one operating
goal.

## Acquisition policy

The monorepo's Collection Standard is authoritative. Official APIs,
authorized exports, owned local archives and human-saved public pages are
allowed according to their source classification. For the capture core a
challenge, an access-denied response or withdrawn access is a stop condition
for that route. The Grailed flow's two routes are described in
[GRAILED_ENGINE.md](GRAILED_ENGINE.md).

The embedded Grailed parser can process synthetic fixtures, manually saved
public pages, and responses from the public read-only Algolia search
configuration exposed by Grailed's frontend. Private and authenticated
resources remain out of scope.
