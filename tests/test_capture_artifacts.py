"""Tests for the atomic artifact bundle (Collection Standard step 8)."""

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from fmi.capture import artifacts
from fmi.capture.artifacts import ArtifactBundle, ArtifactError

HTML = "<html><body>Palace knit navy</body></html>"
TEXT = "Palace knit navy"
STRUCTURED = {"title": "Palace knit navy", "price": {"value": 120, "currency": "USD"}}
PNG = b"\x89PNG\r\n\x1a\nfakepixels"


def _bundle(tmp_path, obs="obs-1"):
    return ArtifactBundle(
        source="grailed",
        observation_id=obs,
        observed_date=date(2026, 7, 23),
        root=tmp_path,
    )


def test_write_full_bundle(tmp_path):
    result = _bundle(tmp_path).write(
        raw_html=HTML, visible_text=TEXT, structured=STRUCTURED, screenshot=PNG
    )
    base = tmp_path / "grailed" / "2026-07-23" / "obs-1"
    assert Path(result.observation_dir) == base
    assert Path(result.raw_html_path).read_text(encoding="utf-8") == HTML
    assert Path(result.visible_text_path).read_text(encoding="utf-8") == TEXT
    assert json.loads(Path(result.structured_json_path).read_text(encoding="utf-8")) == STRUCTURED
    assert Path(result.screenshot_path).read_bytes() == PNG


def test_sha256_computed_per_payload_and_stable(tmp_path):
    result = _bundle(tmp_path, "obs-a").write(raw_html=HTML, screenshot=PNG)
    assert result.sha256_by_name["raw_html"] == hashlib.sha256(HTML.encode()).hexdigest()
    assert result.sha256_by_name["screenshot"] == hashlib.sha256(PNG).hexdigest()
    # content_sha256 is the primary payload hash (raw HTML for pages).
    assert result.content_sha256 == result.sha256_by_name["raw_html"]
    # Identical bytes always hash identically across bundles.
    again = _bundle(tmp_path, "obs-b").write(raw_html=HTML, screenshot=PNG)
    assert again.content_sha256 == result.content_sha256


def test_manifest_marks_success_with_matching_hashes(tmp_path):
    result = _bundle(tmp_path).write(raw_html=HTML, visible_text=TEXT)
    manifest = json.loads(Path(result.manifest_path).read_text(encoding="utf-8"))
    assert manifest["content_sha256"] == result.content_sha256
    assert manifest["files"]["raw.html"]["sha256"] == result.sha256_by_name["raw_html"]
    assert manifest["files"]["visible.txt"]["sha256"] == result.sha256_by_name["visible_text"]


def test_no_temp_files_left_after_success(tmp_path):
    result = _bundle(tmp_path).write(raw_html=HTML, visible_text=TEXT, screenshot=PNG)
    leftovers = [p for p in Path(result.observation_dir).iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_final_files_arrive_via_temp_then_replace(tmp_path, monkeypatch):
    replaced = []
    real_replace = artifacts.os.replace

    def spy(src, dst):
        replaced.append((str(src), str(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(artifacts.os, "replace", spy)
    result = _bundle(tmp_path).write(raw_html=HTML, screenshot=PNG)
    finals = {dst for _src, dst in replaced}
    assert result.raw_html_path in finals
    assert result.screenshot_path in finals
    assert result.manifest_path in finals
    for src, dst in replaced:
        assert src.endswith(".tmp")
        assert Path(src).parent == Path(dst).parent


def test_partial_write_leaves_no_final_file(tmp_path, monkeypatch):
    calls = {"n": 0}
    real_write = artifacts._write_bytes

    def flaky(path, data):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        real_write(path, data)

    monkeypatch.setattr(artifacts, "_write_bytes", flaky)
    with pytest.raises(OSError):
        _bundle(tmp_path).write(raw_html=HTML, visible_text=TEXT, screenshot=PNG)
    base = tmp_path / "grailed" / "2026-07-23" / "obs-1"
    assert [p for p in base.iterdir()] == []


def test_screenshot_must_be_bytes(tmp_path):
    with pytest.raises(ArtifactError):
        _bundle(tmp_path).write(raw_html=HTML, screenshot="not-bytes")
    base = tmp_path / "grailed" / "2026-07-23" / "obs-1"
    assert not base.exists() or list(base.iterdir()) == []


def test_at_least_one_payload_required(tmp_path):
    with pytest.raises(ArtifactError):
        _bundle(tmp_path).write()


def test_structured_only_bundle_hashes_structured(tmp_path):
    result = _bundle(tmp_path).write(structured=STRUCTURED)
    assert result.raw_html_path is None
    assert result.content_sha256 == result.sha256_by_name["structured_json"]


def test_observation_columns_shape(tmp_path):
    result = _bundle(tmp_path).write(raw_html=HTML, visible_text=TEXT, screenshot=PNG)
    columns = result.observation_columns()
    assert set(columns) == {
        "content_sha256",
        "raw_html_path",
        "visible_text_path",
        "screenshot_path",
    }
    assert all(isinstance(v, str) for v in columns.values())
