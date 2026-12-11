# Corpus Backup

The realized-sales corpus (sized in [`SOURCE_STATUS.md`](SOURCE_STATUS.md))
lives in the production database. Raw captures
cannot rebuild it — the merge dedupes, links and normalizes — so the nightly
export below is the independent second copy. Code: `src/fmi/orchestration/backup_flows.py`.
Restore check: `scripts/restore_drill.py`.

## What is exported

| Table | Chunking | Filter |
|---|---|---|
| `sale_events` | month of `sold_at` | — |
| `listing_snapshots` | month of `observed_at` | `lower(status) = 'sold'` only — the realized-sales evidence; active ask rows are re-capturable from the live sites, sold history is not |
| `resale_listings` | one `full` snapshot, rewritten nightly | — (no event-time column; it is the catalog dimension) |
| `raw_observations` | month of `observed_at` | — |
| `capture_runs` | month of `started_at` | — |

Rows with a NULL event time land in an `unknown` chunk rather than being
dropped. Columns and types follow the Unified Schema sheet, so restored
files carry the exact schema the analytics layer expects.

## Where

Cloudflare R2, bucket `$R2_BUCKET`, prefix `backups/corpus/`:

```
backups/corpus/<table>/month=YYYY-MM/<table>-YYYY-MM.parquet   (zstd)
backups/corpus/resale_listings/full/resale_listings.parquet
backups/corpus/manifest.json                # canonical, written LAST (success marker)
backups/corpus/manifests/manifest-<UTC>.json  # dated history of every run
```

The manifest records, per table: total row count, min/max event time, and
per chunk: exact row count, sha256, byte size, object key, export time.

## How the nightly run stays cheap

Deployment `nightly-corpus-export` (prefect.yaml) runs at **07:30 UTC**,
after the 06:00 incremental has merged. Chunk keys are deterministic, so a
re-export overwrites in place. Each night the flow re-exports only: the
current month (always), any month never exported, and **any month whose
row count differs from the manifest** — that last rule is what catches
archive harvests writing rows into historical months. Credentials resolve
exactly like every other flow: Prefect Secret blocks via
`load_runtime_secrets()` on workers, `.env` via dotenv locally.

Manual runs (from the repo root, with `.env` present):

```bash
# first run / disaster rebuild of every month chunk
prefect deployment run 'nightly-corpus-export/nightly-corpus-export' -p force_all=true
# targeted re-export
python -c "from fmi.orchestration.backup_flows import nightly_corpus_export as f; f(tables=['sale_events'], months=['2019-06'])"
```

## How to restore

1. `python scripts/restore_drill.py --table <t> --chunk <YYYY-MM>` proves a
   chunk restores; for a real restore, download every key listed under the
   table's `chunks` in `manifest.json`, verify each sha256, then load:
   `CREATE TABLE t AS SELECT * FROM read_parquet('chunks/*.parquet')` in
   DuckDB (or COPY into Postgres — column order matches the schema DDL).
2. `resale_listings` is a point-in-time snapshot: it restores the catalog
   as of the last nightly run, which is the correct pairing for the
   sold-side tables exported the same night.
3. What is NOT here: ask-side (`active`/`past`) listing_snapshots and the
   non-corpus tables (embeddings, signals, etc.) — all re-derivable or
   re-capturable.

## Drill cadence

Run `scripts/restore_drill.py` by hand **monthly**, and after any change
to `backup_flows.py`. It downloads the latest manifest plus one chunk,
loads the chunk into a scratch DuckDB, and asserts size, sha256, row
count, schema, and event-time bounds against the manifest. A failed drill
means the backup cannot be trusted; investigate before the next nightly
overwrite replaces the evidence.

Verification status (2026-08-05): the export engine, manifest merge and
drill were verified end to end against a scratch DuckDB with a temporary
directory as the uploader, and the object-store path was verified with a
single-table (`capture_runs`) export and drill. That is the extent of what
this document records as verified; a full five-table export is triggered
with `force_all=true`.
