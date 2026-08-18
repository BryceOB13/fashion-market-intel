"""Nightly publish of the reader-facing snapshot.

Runs after the ingest flow, reads Neon, writes Parquet to the private R2
prefix. It is its own flow rather than a task on the ingest flow so that a
failed publish never rolls back a good ingest, and so the snapshot can be
rebuilt on demand without re-capturing anything.

The salt is a Secret block like every other credential. It must be the SAME
value on every run: a rotated salt changes every `listing_key`, which
silently breaks any join a reader built against last week's build.
"""

from __future__ import annotations

import os

from fmi.lake.publish import SALT_ENV, attach_r2, publish
from fmi.orchestration.prefect_flows import load_runtime_secrets

try:
    from prefect import flow, get_run_logger
except ImportError:  # local runs without prefect installed
    flow = None

SHARE_SECRETS = {
    "DATABASE_URL": "fmi-postgres-dsn",
    "R2_ACCESS_KEY_ID": "fmi-r2-access-key-id",
    "R2_SECRET_ACCESS_KEY": "fmi-r2-secret-access-key",
    "R2_ENDPOINT_URL": "fmi-r2-endpoint",
    "R2_BUCKET": "fmi-r2-bucket",
    SALT_ENV: "fmi-share-salt",
}

# Builds older than this are pruned. Long enough that a number quoted in a
# conversation still resolves, short enough that a revoked reader
# credential does not keep working against a live path forever.
KEEP_BUILDS = 14


def run(build: str | None = None) -> dict:
    import duckdb

    load_runtime_secrets(SHARE_SECRETS)
    missing = [k for k in SHARE_SECRETS if not os.environ.get(k)]
    if missing:
        raise RuntimeError(f"missing credentials: {missing}")

    con = duckdb.connect()
    attach_r2(con)
    result = publish(
        os.environ["DATABASE_URL"],
        f"s3://{os.environ['R2_BUCKET']}",
        build=build,
        con=con,
    )
    return {
        "build": result.build,
        "rows": result.rows,
        "first_sale": result.first_sale,
        "last_sale": result.last_sale,
        "rows_by_year": result.years,
        "prefix": result.prefix,
    }


if flow is not None:

    @flow(name="fmi-share-snapshot", log_prints=True)
    def share_snapshot(build: str | None = None) -> dict:
        out = run(build)
        get_run_logger().info(
            "published build %s: %s rows, %s to %s",
            out["build"], f"{out['rows']:,}", out["first_sale"],
            out["last_sale"],
        )
        return out


if __name__ == "__main__":
    import json

    print(json.dumps(run(), indent=2))
