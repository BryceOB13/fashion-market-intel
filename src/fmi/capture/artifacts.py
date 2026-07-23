"""Atomic artifact bundle for raw observations.

Implements Collection Standard step 8 (Artifact bundle): save raw HTML,
visible text, structured or extracted JSON and the full-page screenshot;
compute SHA-256 for each payload and write atomically before marking
the observation successful.

Supports both local filesystem storage and S3-compatible cloud storage
(Cloudflare R2). When S3 credentials are configured, artifacts are
uploaded to S3 with local filesystem fallback.

Layout:
- Local: settings.artifacts_dir/<source>/<YYYY-MM-DD>/<observation_id>/
- S3: s3://{bucket}/artifacts/<source>/<YYYY-MM-DD>/<observation_id>/

Files: raw.html, visible.txt, structured.json, screenshot.png, manifest.json

Every payload is written atomically: locally via temp files + os.replace,
in S3 via direct PUT (already atomic per object). The manifest is written
last as the success marker.
"""

from __future__ import annotations

import hashlib
import logging
import json
import os
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

from fmi.config import settings

__all__ = ["ArtifactBundle", "ArtifactError", "ArtifactResult"]

_FILENAMES: dict[str, str] = {
    "raw_html": "raw.html",
    "visible_text": "visible.txt",
    "structured_json": "structured.json",
    "screenshot": "screenshot.png",
}

# Order of preference for the raw_observations.content_sha256 primary
# payload hash (Unified Schema: hash of normalized raw payload).
_PRIMARY_ORDER = ("raw_html", "structured_json", "visible_text", "screenshot")

MANIFEST_NAME = "manifest.json"

# S3 object key prefix for artifacts
_S3_ARTIFACTS_PREFIX = "artifacts"

logger = logging.getLogger(__name__)


def _get_s3_client():
    """Get S3 client if credentials are configured."""
    if not settings.use_cloud_storage:
        return None
    
    try:
        import boto3
        from botocore.config import Config
        
        # Configure S3 client for R2
        s3_config = Config(
            s3={'addressing_style': 'virtual'},
            signature_version='s3v4',
            region_name=settings.s3_region,
        )
        
        return boto3.client(
            's3',
            endpoint_url=settings.s3_endpoint,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            config=s3_config,
        )
    except ImportError:
        # boto3 not installed - fall back to local storage
        return None
    except Exception:
        # Any other error - fall back to local storage
        return None


def _s3_object_key(source: str, observed_date: date, observation_id: str, filename: str) -> str:
    """Build S3 object key for an artifact."""
    return f"{_S3_ARTIFACTS_PREFIX}/{source}/{observed_date.isoformat()}/{observation_id}/{filename}"


class ArtifactError(ValueError):
    """Raised when an artifact bundle cannot be written safely (step 8)."""


@dataclass(frozen=True)
class ArtifactResult:
    """Paths and hashes of a successfully written bundle (step 8).

    Field names map onto raw_observations columns: content_sha256 is
    the hash of the primary payload; the *_path fields are immutable
    local storage paths.
    """

    observation_dir: str
    content_sha256: str
    raw_html_path: str | None
    visible_text_path: str | None
    structured_json_path: str | None
    screenshot_path: str | None
    manifest_path: str
    sha256_by_name: dict[str, str]

    def observation_columns(self) -> dict[str, str | None]:
        """The raw_observations column values this bundle provides."""
        return {
            "content_sha256": self.content_sha256,
            "raw_html_path": self.raw_html_path,
            "visible_text_path": self.visible_text_path,
            "screenshot_path": self.screenshot_path,
        }


def _write_bytes(path: Path, data: bytes) -> None:
    """Write bytes and flush them to disk before returning."""
    with open(path, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


class ArtifactBundle:
    """Atomic writer for one observation's raw artifacts (step 8).

    Files land under settings.artifacts_dir/<source>/<date>/<observation_id>/
    unless a different root is supplied. SHA-256 is computed per payload
    before anything is marked successful; all payloads are staged to
    temporary files first and only then moved into place with
    os.replace, with the manifest written last as the success marker.
    """

    def __init__(
        self,
        source: str,
        observation_id: str,
        observed_date: date | None = None,
        root: "Path | str | None" = None,
    ) -> None:
        if not source or not observation_id:
            raise ArtifactError("source and observation_id are required for the artifact path.")
        self.source = source
        self.observation_id = str(observation_id)
        self.observed_date = observed_date or datetime.now(timezone.utc).date()
        base = Path(root) if root is not None else settings.artifacts_dir
        self.observation_dir = (
            base / self.source / self.observed_date.isoformat() / self.observation_id
        )

    def write(
        self,
        raw_html: "str | bytes | None" = None,
        visible_text: "str | bytes | None" = None,
        structured: "dict | list | str | bytes | None" = None,
        screenshot: bytes | None = None,
    ) -> ArtifactResult:
        """Write the bundle atomically and return paths plus hashes.

        Collection Standard step 8 acceptance: SHA-256 is computed for
        each payload before the observation is marked successful, and
        every file is written atomically (local: temp files + os.replace,
        S3: direct PUT). Returns paths appropriate for the storage backend.
        Raises ArtifactError when no payload is given or a payload has the wrong type.
        """
        payloads: dict[str, bytes] = {}
        if raw_html is not None:
            payloads["raw_html"] = self._encode_text("raw_html", raw_html)
        if visible_text is not None:
            payloads["visible_text"] = self._encode_text("visible_text", visible_text)
        if structured is not None:
            payloads["structured_json"] = self._encode_structured(structured)
        if screenshot is not None:
            if not isinstance(screenshot, (bytes, bytearray)):
                raise ArtifactError("screenshot must be bytes (PNG payload).")
            payloads["screenshot"] = bytes(screenshot)
        if not payloads:
            raise ArtifactError("Artifact bundle requires at least one payload (step 8).")

        # Hash every payload before any success marker exists.
        hashes = {name: hashlib.sha256(data).hexdigest() for name, data in payloads.items()}
        primary = next(name for name in _PRIMARY_ORDER if name in payloads)

        # Prepare manifest
        manifest = {
            "source": self.source,
            "observation_id": self.observation_id,
            "observed_date": self.observed_date.isoformat(),
            "written_at": datetime.now(timezone.utc).isoformat(),
            "content_sha256": hashes[primary],
            "files": {
                _FILENAMES[name]: {"sha256": hashes[name], "bytes": len(payloads[name])}
                for name in payloads
            },
            "storage_backend": None,  # Will be set below
        }
        manifest_bytes = json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8")

        # Try S3 first if configured
        s3_client = _get_s3_client()
        if not (s3_client and settings.s3_bucket):
            # The OTHER way this goes quiet: use_cloud_storage returns
            # False when any one R2 variable is missing from the runtime
            # environment, and then there is no error at all -- just a
            # local write. In a Prefect worker loading secrets from a
            # block, one absent key silently disables durability.
            logger.warning(
                "cloud storage not configured (endpoint=%s bucket=%s) -- "
                "artifacts go to local disk only",
                bool(settings.s3_endpoint), bool(settings.s3_bucket))
            if settings.require_cloud_storage:
                raise ArtifactError(
                    "cloud storage not configured and "
                    "FMI_REQUIRE_CLOUD_STORAGE is set")
        if s3_client and settings.s3_bucket:
            try:
                return self._write_to_s3(
                    s3_client, payloads, hashes, primary, manifest, manifest_bytes
                )
            except Exception as s3_error:
                # Fall back to local storage if S3 fails -- but SAY SO.
                #
                # Logged at error level, not printed: a silent local
                # fallback would leave the bucket empty while every run
                # reported success.
                logger.error(
                    "R2 upload FAILED, falling back to local disk -- raw "
                    "artifacts are NOT durable: %s", s3_error)
                if settings.require_cloud_storage:
                    raise ArtifactError(
                        "R2 upload failed and FMI_REQUIRE_CLOUD_STORAGE is "
                        f"set: {s3_error}") from s3_error
        
        # Local filesystem storage
        return self._write_to_local(payloads, hashes, primary, manifest_bytes)

    def _write_to_local(
        self,
        payloads: dict[str, bytes],
        hashes: dict[str, str],
        primary: str,
        manifest_bytes: bytes,
    ) -> ArtifactResult:
        """Write artifacts to local filesystem."""
        self.observation_dir.mkdir(parents=True, exist_ok=True)
        
        # Stage everything first; only replace into place once every
        # temp write succeeded. The manifest goes last as the success
        # marker.
        staged: list[tuple[Path, Path]] = []
        try:
            for name, data in payloads.items():
                final = self.observation_dir / _FILENAMES[name]
                staged.append((self._stage(final, data), final))
            manifest_final = self.observation_dir / MANIFEST_NAME
            staged.append((self._stage(manifest_final, manifest_bytes), manifest_final))
        except BaseException:
            for temp, _final in staged:
                temp.unlink(missing_ok=True)
            raise

        for temp, final in staged:
            os.replace(temp, final)

        paths = {
            name: str(self.observation_dir / _FILENAMES[name]) if name in payloads else None
            for name in _FILENAMES
        }
        
        return ArtifactResult(
            observation_dir=str(self.observation_dir),
            content_sha256=hashes[primary],
            raw_html_path=paths["raw_html"],
            visible_text_path=paths["visible_text"],
            structured_json_path=paths["structured_json"],
            screenshot_path=paths["screenshot"],
            manifest_path=str(self.observation_dir / MANIFEST_NAME),
            sha256_by_name=hashes,
        )

    def _write_to_s3(
        self,
        s3_client,
        payloads: dict[str, bytes],
        hashes: dict[str, str],
        primary: str,
        manifest: dict,
        manifest_bytes: bytes,
    ) -> ArtifactResult:
        """Write artifacts to S3 (Cloudflare R2)."""
        bucket = settings.s3_bucket
        
        # Upload all payloads
        uploaded_keys = {}
        for name, data in payloads.items():
            key = _s3_object_key(
                self.source, self.observed_date, self.observation_id, _FILENAMES[name]
            )
            try:
                s3_client.put_object(
                    Bucket=bucket,
                    Key=key,
                    Body=data,
                    ContentType=self._get_content_type(_FILENAMES[name]),
                    Metadata={'sha256': hashes[name]},
                )
                uploaded_keys[name] = key
            except Exception as e:
                # If any upload fails, try to clean up already uploaded objects
                for uploaded_name, uploaded_key in uploaded_keys.items():
                    try:
                        s3_client.delete_object(Bucket=bucket, Key=uploaded_key)
                    except Exception:
                        pass
                raise ArtifactError(f"S3 upload failed for {name}: {e}") from e
        
        # Upload manifest last (success marker)
        manifest_key = _s3_object_key(
            self.source, self.observed_date, self.observation_id, MANIFEST_NAME
        )
        manifest['storage_backend'] = 's3'
        manifest_bytes = json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8")
        
        try:
            s3_client.put_object(
                Bucket=bucket,
                Key=manifest_key,
                Body=manifest_bytes,
                ContentType='application/json',
                Metadata={'sha256': hashlib.sha256(manifest_bytes).hexdigest()},
            )
        except Exception as e:
            # Clean up all uploaded objects if manifest fails
            for name, key in uploaded_keys.items():
                try:
                    s3_client.delete_object(Bucket=bucket, Key=key)
                except Exception:
                    pass
            raise ArtifactError(f"S3 manifest upload failed: {e}") from e
        
        # Build S3 URLs for paths
        s3_url = f"s3://{bucket}"
        paths = {
            name: f"{s3_url}/{_s3_object_key(self.source, self.observed_date, self.observation_id, _FILENAMES[name])}"
            if name in payloads else None
            for name in _FILENAMES
        }
        
        return ArtifactResult(
            observation_dir=f"{s3_url}/{_S3_ARTIFACTS_PREFIX}/{self.source}/{self.observed_date.isoformat()}/{self.observation_id}",
            content_sha256=hashes[primary],
            raw_html_path=paths["raw_html"],
            visible_text_path=paths["visible_text"],
            structured_json_path=paths["structured_json"],
            screenshot_path=paths["screenshot"],
            manifest_path=f"{s3_url}/{manifest_key}",
            sha256_by_name=hashes,
        )

    def _stage(self, final: Path, data: bytes) -> Path:
        """Write data to a temp file next to its final path."""
        temp = final.parent / f".{final.name}.{uuid.uuid4().hex}.tmp"
        _write_bytes(temp, data)
        return temp

    @staticmethod
    def _encode_text(name: str, value: "str | bytes") -> bytes:
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        if isinstance(value, str):
            return value.encode("utf-8")
        raise ArtifactError(f"{name} must be str or bytes, got {type(value).__name__}.")

    @staticmethod
    def _encode_structured(value: "dict | list | str | bytes") -> bytes:
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        if isinstance(value, str):
            return value.encode("utf-8")
        if isinstance(value, (dict, list)):
            try:
                return json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2).encode(
                    "utf-8"
                )
            except (TypeError, ValueError) as exc:
                raise ArtifactError(f"structured payload is not JSON serializable: {exc}") from exc
        raise ArtifactError(
            f"structured must be dict, list, str or bytes, got {type(value).__name__}."
        )

    @staticmethod
    def _get_content_type(filename: str) -> str:
        """Get MIME type based on file extension."""
        if filename.endswith('.html'):
            return 'text/html'
        elif filename.endswith('.txt'):
            return 'text/plain'
        elif filename.endswith('.json'):
            return 'application/json'
        elif filename.endswith('.png'):
            return 'image/png'
        else:
            return 'application/octet-stream'
