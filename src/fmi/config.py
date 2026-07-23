"""Runtime configuration.

Paths default to a local layout under the repo; every location can be
overridden with an FMI_* environment variable. The streetwear detector's
code now lives under packages/, while its multi-gigabyte runtime data can
remain in the original sibling folder (or be relocated with one override).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def repo_root() -> Path:
    """Walk up from this file to the directory that contains spec/."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "spec" / "unified_schema.json").exists():
            return parent
    # installed without the repo: fall back to cwd
    return Path.cwd()


def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    return Path(raw).expanduser() if raw else default


@dataclass(frozen=True)
class Settings:
    root: Path = field(default_factory=repo_root)

    @property
    def data_dir(self) -> Path:
        return _env_path("FMI_DATA_DIR", self.root / "data")

    @property
    def duckdb_path(self) -> Path:
        return _env_path("FMI_DUCKDB_PATH", self.data_dir / "fmi.duckdb")

    @property
    def parquet_dir(self) -> Path:
        """Partitioned Parquet lake root (Table Model: suggested partitions)."""
        return _env_path("FMI_PARQUET_DIR", self.data_dir / "lake")

    @property
    def artifacts_dir(self) -> Path:
        """Immutable raw capture artifacts: HTML, visible text, screenshots."""
        return _env_path("FMI_ARTIFACTS_DIR", self.data_dir / "artifacts")

    @property
    def lancedb_dir(self) -> Path:
        return _env_path("FMI_LANCEDB_DIR", self.data_dir / "lancedb")

    @property
    def streetwear_package_dir(self) -> Path:
        """Embedded streetwear detector source tree in the monorepo."""
        return _env_path(
            "FMI_STREETWEAR_PACKAGE_DIR",
            self.root / "packages" / "streetwear-trend-detector",
        )

    @property
    def streetwear_runtime_dir(self) -> Path:
        """Detector runtime root containing its large data/ and cache/ trees.

        Code belongs in the monorepo package. Large owned archives are not
        duplicated into Git: prefer colocated runtime data when present,
        otherwise fall back to the original sibling checkout.
        """
        configured = os.environ.get("FMI_STREETWEAR_RUNTIME_DIR")
        if configured:
            return Path(configured).expanduser()
        if (self.streetwear_package_dir / "data" / "subset").is_dir():
            return self.streetwear_package_dir
        sibling = self.root.parent / "streetwear-trend-detector"
        if sibling.is_dir():
            return sibling
        return self.streetwear_package_dir

    @property
    def reddit_archive_dir(self) -> Path:
        """Existing local Reddit archive (streetwear-trend-detector subset)."""
        return _env_path(
            "FMI_REDDIT_ARCHIVE_DIR",
            self.streetwear_runtime_dir / "data" / "subset",
        )

    @property
    def trends_db_path(self) -> Path:
        """Reddit-discourse rollup DuckDB read by the MCP discourse tools.

        Set FMI_TRENDS_DB to point at it explicitly; otherwise it is
        expected at the root of the detector runtime directory.
        """
        return _env_path(
            "FMI_TRENDS_DB",
            self.streetwear_runtime_dir / "trends.duckdb",
        )

    @property
    def google_trends_cache_dir(self) -> Path:
        """Detector's cached global Google Trends series."""
        return _env_path(
            "FMI_GOOGLE_TRENDS_CACHE_DIR",
            self.streetwear_runtime_dir / "cache" / "gtrends",
        )

    @property
    def google_trends_regions_dir(self) -> Path:
        """Detector's cached regional Google Trends series."""
        return _env_path(
            "FMI_GOOGLE_TRENDS_REGIONS_DIR",
            self.streetwear_runtime_dir / "cache" / "gtrends_regions",
        )

    @property
    def spec_dir(self) -> Path:
        return self.root / "spec"

    # API credentials are read from the environment only; never stored.
    @property
    def ebay_oauth_token(self) -> str | None:
        return os.environ.get("EBAY_OAUTH_TOKEN")

    @property
    def stockx_api_key(self) -> str | None:
        return os.environ.get("STOCKX_API_KEY")

    @property
    def stockx_oauth_token(self) -> str | None:
        return os.environ.get("STOCKX_OAUTH_TOKEN")

    @property
    def exa_api_key(self) -> str | None:
        return os.environ.get("EXA_API_KEY")

    # Proxy configuration for browser fallback
    @property
    def proxy_url(self) -> str | None:
        """Proxy URL for browser fallback (FMI_PROXY_URL)."""
        return os.environ.get("FMI_PROXY_URL")

    # Cloud infrastructure (Neon PostgreSQL + Cloudflare R2)
    @property
    def postgres_dsn(self) -> str | None:
        """Neon PostgreSQL connection string."""
        return os.environ.get("DATABASE_URL")

    @property
    def s3_endpoint(self) -> str | None:
        """Cloudflare R2 S3-compatible endpoint URL."""
        return os.environ.get("R2_ENDPOINT_URL")

    @property
    def s3_access_key(self) -> str | None:
        """Cloudflare R2 access key ID."""
        return os.environ.get("R2_ACCESS_KEY_ID")

    @property
    def s3_secret_key(self) -> str | None:
        """Cloudflare R2 secret access key."""
        return os.environ.get("R2_SECRET_ACCESS_KEY")

    @property
    def s3_bucket(self) -> str | None:
        """Cloudflare R2 bucket name (example-artifacts)."""
        return os.environ.get("R2_BUCKET")

    @property
    def s3_region(self) -> str:
        """S3 region for R2 (auto for Cloudflare)."""
        return os.environ.get("R2_REGION", "auto")

    @property
    def require_cloud_storage(self) -> bool:
        """Fail loudly instead of writing artifacts to a worker's disk.

        Set FMI_REQUIRE_CLOUD_STORAGE=1 in any environment where a local
        write is worthless -- which is every Prefect worker, because that
        disk goes away. Off by default so local development still works.
        """
        return os.environ.get("FMI_REQUIRE_CLOUD_STORAGE", "").strip() not in \
            ("", "0", "false", "False")

    @property
    def use_cloud_storage(self) -> bool:
        """Whether to use cloud storage (R2) instead of local filesystem."""
        return all([
            self.s3_endpoint,
            self.s3_access_key,
            self.s3_secret_key,
            self.s3_bucket,
        ])

    @property
    def use_postgres(self) -> bool:
        """Whether to use PostgreSQL instead of DuckDB."""
        return self.postgres_dsn is not None


settings = Settings()
