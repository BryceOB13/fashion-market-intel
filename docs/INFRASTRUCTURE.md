# Infrastructure and deployment

What external services the engine can use, how the scheduled flows are
deployed, and how credentials reach a run. Everything here is optional for
reading the code or running the tests: with no environment variables set, the
system runs against a local DuckDB file and local artifact directories.

**No secret values and no account identifiers belong in this file.** It names
the *kinds* of resources and the variables that point at them. Real values live
in a gitignored `.env` for local work and in Prefect Secret blocks for scheduled
runs. When a variable is added or removed in code, update
[`.env.example`](../.env.example) in the same change.

## Services

| Service | Purpose | How the code finds it |
|---|---|---|
| **PostgreSQL** (a managed, pooled instance in the reference deployment) | The canonical data model at corpus scale | `DATABASE_URL`; Secret block `fmi-postgres-dsn` |
| **S3-compatible object storage** (Cloudflare R2 in the reference deployment) | Raw capture artifacts, the Parquet lake, corpus backups, the shared snapshot | `R2_ENDPOINT_URL`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`; Secret blocks `fmi-r2-*` |
| **Egress proxy** (optional) | A fixed set of egress addresses for the Grailed search client and the browser collector | `FMI_PROXY_URL`, `FMI_PROXY_LIST`; Secret blocks `fmi-proxy-url`, `fmi-proxy-list` |
| **Prefect Cloud** | Scheduling and run history for the flows in `src/fmi/orchestration/` | Local Prefect profile; deployments in [`../prefect.yaml`](../prefect.yaml) |
| **eBay / StockX / Exa** | Source and enrichment APIs | `EBAY_*`, `STOCKX_*`, `EXA_API_KEY` (StockX additionally needs developer-program approval) |

`DATABASE_URL` selects PostgreSQL in `fmi.db.connection.connect`; without it,
`connect` falls back to the local DuckDB file. The `R2_*` variables feed the
artifact and Parquet writers; when they are absent, artifacts are written to
local disk. Setting `FMI_REQUIRE_CLOUD_STORAGE=1` turns a missing or failing
object-store configuration into an error instead of a local write, which is the
right setting on any worker whose disk is ephemeral.

Use a storage token scoped to the one bucket, and a pooled connection string
for the database. One consequence of pooling is worth knowing before writing
SQL against it: see the `search_path` note in `scripts/price_ladder.py`.

## Prefect deployment

`prefect.yaml` defines three deployments: the daily Grailed incremental, a
manually triggered full backfill, and the nightly corpus export
([`BACKUP.md`](BACKUP.md)).

All three deployments target one work pool:

| Pool | Type | Runs where | Used for |
| --- | --- | --- | --- |
| `fmi-serverless` | `prefect:managed` | Prefect's infrastructure | All API-based collection and the backup export. The image is the stock `prefecthq/prefect-client`; project dependencies install per run via `pip_packages`. |

The Playwright browser route cannot run there: Chromium needs system
packages the fixed image does not permit, and `playwright` is deliberately
absent from `pip_packages`. Running it takes a `process` work pool with a
worker on a machine that has Chromium installed. **No deployment in this
repository targets such a pool**, so on the deployments as defined the
browser route cannot start (Playwright is not installed on the runner) and a
partition for which the search client raises `AccessBlockedError` is recorded
as failed.

Managed-execution constraints that shaped the design:

- **Official images only.** Dependencies are listed in `pip_packages`, and the
  cloned tree is installed with `pip install --no-deps .` in the pull step. The
  project uses a `src/` layout and the runner puts the clone root, not `src/`,
  on `sys.path`, so installing the package is the fix that does not depend on
  path semantics.
- **Ephemeral filesystem.** This is why `data/manifests/` is exempted from
  `.gitignore`: a partition manifest reaches the runner only if it is
  committed to the copy being deployed. This repository ships a synthetic
  example manifest only; the planner regenerates a real one (see
  [`GRAILED_ENGINE.md`](GRAILED_ENGINE.md)). When the manifest a deployment
  names is absent, the flow plans the index by price interval at the start of
  the run.
- **A one-day run timeout**, which bounds how much a single backfill run may
  attempt.

The repository is public, so the `git_clone` pull step clones without an
access token and no Git credential block exists. The `repository` URL in
`prefect.yaml` is this repository's public clone URL; a fork changes that one
line to deploy from its own copy. A private fork would also add an
`access_token` resolved from a Secret block at run time.

### Secrets resolve per run, not at deploy time

A `{{ prefect.blocks.secret.* }}` template placed in `prefect.yaml` is resolved
when the deployment is created, and the literal value is stored in the
deployment record, where `prefect deployment inspect` prints it. The flows
therefore never template secrets. `load_runtime_secrets()` in
`src/fmi/orchestration/prefect_flows.py` reads the blocks at the start of each
run, so the deployment stores only block names. It is opt-in
(`FMI_LOAD_RUNTIME_SECRETS=1`, set in the deployment's job variables) so that a
local run or a test cannot pull the deployment's blocks and silently repoint
its database. `tests/test_grailed_engine.py` asserts that `prefect.yaml`
contains no secret template.

| Block name | What it holds |
| --- | --- |
| `fmi-postgres-dsn` | Pooled PostgreSQL connection string |
| `fmi-r2-access-key-id`, `fmi-r2-secret-access-key` | Object-store access key pair |
| `fmi-r2-endpoint`, `fmi-r2-bucket` | Object-store endpoint URL and bucket name |
| `fmi-proxy-url`, `fmi-proxy-list` | Proxy URL(s), credentials embedded |
| `fmi-exa-api-key` | Exa API key (the flows that spend it stay manually triggered) |
| `fmi-share-salt` | Salt for the hashed listing keys in the data share (`share_flow.py`); must stay constant across builds |

Rotation has the same shape for every block: issue a new value at the provider,
edit the block, and rerun a deployment to confirm. No redeploy is needed,
because blocks resolve at run time. Treat any credential that appears outside
its secret store as compromised: revoke it at the provider first, then reissue.

## Egress configuration

`FMI_PROXY_URL` is a single proxy; `FMI_PROXY_LIST` is a comma-separated list.
`proxy_pool()` in `prefect_flows.py` binds each worker to one entry, and a pool
of `[None]` means direct egress, which is what local runs and tests use.
`NO_PROXY` in the deployment keeps the orchestration API, the database and the
object store off the proxy.

Routes that are calibrated as plain direct requests pin that explicitly. The
GOAT variant client, for example, sets `trust_env=False` so ambient
`HTTPS_PROXY` variables cannot change the route it was calibrated on. Keep
proxy variables project-scoped (in `.env`), not exported globally.

## Browser collectors

`src/fmi/capture/fallback/` holds a Playwright-based collector family:
`browser_fallback.py` is the generic base (rendered pages, optional proxy
egress with round-robin rotation, a fixed inter-request delay, and the
browser context configuration listed in
[`GRAILED_ENGINE.md`](GRAILED_ENGINE.md)), with per-source subclasses.

- They need a process worker with Chromium; no deployment in `prefect.yaml`
  provides one (see above).
- They are the second route, not the default. Where a plain HTTP route is
  calibrated (Vinted product pages, the GOAT variant endpoint, Poshmark brand
  hubs; see [`SOURCE_STATUS.md`](SOURCE_STATUS.md)), the plain route is used. In
  the Grailed flows, the browser collector is used for a partition only when
  the direct search client raises `AccessBlockedError`.
- Every rendered page is classified before parsing. A page that is not content
  is returned as an error record or raised as `AccessBlockedError`; it is never
  parsed into rows. Mercari has no enumerable public route; its collector is
  retired and returns an error record by design.

Operators are responsible for deciding whether a given route is appropriate
for a given source; see "Responsible use" in the [README](../README.md).

## Reproducing a working checkout

1. `uv sync --all-extras` (see the README). The test suite needs no
   credentials.
2. For live work, `cp .env.example .env` and fill in values from your own
   service accounts.
3. Never commit `.env`.
