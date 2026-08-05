"""End-to-end smoke test for the cloud infrastructure (Neon + R2).

Exercises the three storage paths the Prefect worker depends on:

1. PostgreSQL (Neon): insert a row into capture_runs and read it back.
2. R2 object storage (boto3): put artifacts/test/smoke.txt and get it back.
3. R2 Parquet lake (DuckDB httpfs): write lake/test/smoke.parquet from a
   DataFrame and read it back through DuckDB's S3 interface.

Requires DATABASE_URL and R2_* in the environment (same variables the
worker resolves from Prefect Secret blocks). Test rows and objects are
cleaned up on success.

Run:  uv run python scripts/smoke_test.py
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from fmi.config import settings  # noqa: E402


def check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
    return ok


def smoke_postgres() -> bool:
    print("1. Neon PostgreSQL (capture_runs round-trip)")
    from fmi.db.connection import connect

    capture_id = str(uuid.uuid4())
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO capture_runs "
            "(capture_id, source, capture_method, started_at, access_basis, result_status) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                capture_id,
                "smoke_test",
                "api",
                datetime.now(timezone.utc),
                "public",
                "success",
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT source, result_status FROM capture_runs WHERE capture_id = %s",
            (capture_id,),
        ).fetchone()
        ok = row is not None and row[0] == "smoke_test" and row[1] == "success"
        conn.execute("DELETE FROM capture_runs WHERE capture_id = %s", (capture_id,))
        conn.commit()
        return check("insert + read back + cleanup", ok, f"capture_id={capture_id}")
    finally:
        conn.close()


def _s3_client():
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        config=Config(signature_version="s3v4", region_name=settings.s3_region),
    )


def smoke_r2_object() -> bool:
    print("2. R2 object storage (artifacts/test/smoke.txt round-trip)")
    key = "artifacts/test/smoke.txt"
    payload = f"fmi smoke test {datetime.now(timezone.utc).isoformat()}"
    s3 = _s3_client()
    s3.put_object(Bucket=settings.s3_bucket, Key=key, Body=payload.encode())
    body = s3.get_object(Bucket=settings.s3_bucket, Key=key)["Body"].read().decode()
    ok = body == payload
    s3.delete_object(Bucket=settings.s3_bucket, Key=key)
    return check("put + get + delete", ok, f"s3://{settings.s3_bucket}/{key}")


def smoke_r2_parquet() -> bool:
    print("3. R2 Parquet lake (lake/test/smoke.parquet via DuckDB httpfs)")
    import duckdb
    import pandas as pd

    df = pd.DataFrame(
        {"term": ["arcteryx", "margiela", "rick owens"], "score": [0.91, 0.87, 0.99]}
    )
    url = f"s3://{settings.s3_bucket}/lake/test/smoke.parquet"
    endpoint_host = settings.s3_endpoint.split("://", 1)[-1]

    conn = duckdb.connect(":memory:")
    conn.execute("INSTALL httpfs; LOAD httpfs;")
    conn.execute(f"SET s3_endpoint='{endpoint_host}';")
    conn.execute(f"SET s3_access_key_id='{settings.s3_access_key}';")
    conn.execute(f"SET s3_secret_access_key='{settings.s3_secret_key}';")
    conn.execute(f"SET s3_region='{settings.s3_region}';")
    conn.execute("SET s3_url_style='path';")
    conn.register("smoke_df", df)
    conn.execute(f"COPY smoke_df TO '{url}' (FORMAT PARQUET)")
    result = conn.execute(f"SELECT count(*), round(sum(score), 2) FROM '{url}'").fetchone()
    ok = result == (3, 2.77)
    _s3_client().delete_object(Bucket=settings.s3_bucket, Key="lake/test/smoke.parquet")
    return check("write + read back + delete", ok, f"{url} rows={result[0]}")


def main() -> int:
    missing = [
        name
        for name, value in [
            ("DATABASE_URL", settings.postgres_dsn),
            ("R2_ENDPOINT_URL", settings.s3_endpoint),
            ("R2_ACCESS_KEY_ID", settings.s3_access_key),
            ("R2_SECRET_ACCESS_KEY", settings.s3_secret_key),
            ("R2_BUCKET", settings.s3_bucket),
        ]
        if not value
    ]
    if missing:
        print(f"Missing environment variables: {', '.join(missing)}")
        return 2

    results = [smoke_postgres(), smoke_r2_object(), smoke_r2_parquet()]
    print("PASS" if all(results) else "FAIL", "—", f"{sum(results)}/3 checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
