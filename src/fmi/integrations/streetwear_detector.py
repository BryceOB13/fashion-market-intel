"""Integration boundary for the embedded streetwear trend detector.

The detector contributes the owned Reddit archive, Google Trends caches,
taxonomy, notebooks and discovery methodology. Fashion Market Intel remains
the canonical event-time model, evidence policy, market ingestion surface and
analyst interface.

Only paths and source health cross this boundary. The large archive is queried
in place and is never copied into Prefect/Dagster results or committed to Git.
Grailed collection continues through FMI's authorized/HITL capture policy; the
legacy package is not exempt from that policy.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fmi.config import Settings, settings


def _count_files(directory: Path, pattern: str) -> int:
    if not directory.is_dir():
        return 0
    return sum(1 for path in directory.glob(pattern) if path.is_file())


def is_materialized_file(path: Path) -> bool:
    """Whether a file has local blocks instead of a cloud-sync placeholder."""
    try:
        file_stat = path.stat()
    except OSError:
        return False
    blocks = getattr(file_stat, "st_blocks", None)
    return file_stat.st_size > 0 and (blocks is None or blocks > 0)


def _count_materialized(directory: Path, pattern: str) -> int:
    if not directory.is_dir():
        return 0
    return sum(
        1
        for path in directory.glob(pattern)
        if path.is_file() and is_materialized_file(path)
    )


@dataclass(frozen=True)
class DetectorStatus:
    """A serializable health snapshot for the shared detector inputs."""

    package_dir: Path
    runtime_dir: Path
    reddit_archive_dir: Path
    google_trends_cache_dir: Path
    google_trends_regions_dir: Path
    package_available: bool
    reddit_archive_available: bool
    reddit_parquet_files: int
    reddit_materialized_files: int
    google_trends_files: int
    google_trends_materialized_files: int
    google_trends_region_files: int
    google_trends_region_materialized_files: int
    runtime_is_external: bool
    grailed_acquisition_mode: str = "fmi_authorized_or_hitl_only"

    @property
    def ready(self) -> bool:
        """True when embedded code and readable cultural data are available."""
        return self.package_available and self.reddit_materialized_files > 0

    @property
    def runtime_fully_materialized(self) -> bool:
        """Whether every discovered archive/cache file is locally readable."""
        return (
            self.ready
            and self.reddit_materialized_files == self.reddit_parquet_files
            and self.google_trends_materialized_files == self.google_trends_files
            and self.google_trends_region_materialized_files
            == self.google_trends_region_files
        )

    def as_dict(self) -> dict[str, Any]:
        body = asdict(self)
        for key, value in tuple(body.items()):
            if isinstance(value, Path):
                body[key] = str(value)
        body["ready"] = self.ready
        body["runtime_fully_materialized"] = self.runtime_fully_materialized
        return body


def detector_status(config: Settings = settings) -> DetectorStatus:
    """Inspect the shared code/data boundary without opening large data files."""
    package_dir = config.streetwear_package_dir
    runtime_dir = config.streetwear_runtime_dir
    archive_dir = config.reddit_archive_dir
    trends_dir = config.google_trends_cache_dir
    regions_dir = config.google_trends_regions_dir
    reddit_counts = [
        (
            _count_files(archive_dir / kind, "*.parquet"),
            _count_materialized(archive_dir / kind, "*.parquet"),
        )
        for kind in ("submissions", "comments")
    ]
    reddit_files = sum(total for total, _ in reddit_counts)
    reddit_materialized = sum(local for _, local in reddit_counts)
    trend_files = _count_files(trends_dir, "*.parquet")
    trend_materialized = _count_materialized(trends_dir, "*.parquet")
    region_files = _count_files(regions_dir, "*.parquet")
    region_materialized = _count_materialized(regions_dir, "*.parquet")
    return DetectorStatus(
        package_dir=package_dir,
        runtime_dir=runtime_dir,
        reddit_archive_dir=archive_dir,
        google_trends_cache_dir=trends_dir,
        google_trends_regions_dir=regions_dir,
        package_available=(package_dir / "pipeline.py").is_file(),
        reddit_archive_available=reddit_files > 0,
        reddit_parquet_files=reddit_files,
        reddit_materialized_files=reddit_materialized,
        google_trends_files=trend_files,
        google_trends_materialized_files=trend_materialized,
        google_trends_region_files=region_files,
        google_trends_region_materialized_files=region_materialized,
        runtime_is_external=runtime_dir.resolve() != package_dir.resolve(),
    )
