"""GOAT ingestion pipeline: Parquet writer plus canonical merge binding."""

from fmi.capture.ingestion.goat.merger import (
    capture_uuid,
    merge_incremental,
    normalize_record,
)
from fmi.capture.ingestion.goat.writer import (
    goat_product_id,
    load_goat_to_postgres,
    write_goat_batch,
    write_goat_data,
)

__all__ = [
    "capture_uuid",
    "goat_product_id",
    "load_goat_to_postgres",
    "merge_incremental",
    "normalize_record",
    "write_goat_batch",
    "write_goat_data",
]
