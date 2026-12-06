"""Tests for the committed, self-contained firmware artifact bundle."""

from __future__ import annotations

from desktop_app.manifest import ChipFamily, FirmwareManifest, KNOWN_REFERENCE_ARTIFACTS
from scripts.verify_artifacts import verify_artifacts


def test_committed_artifacts_match_manifests_and_bundle() -> None:
    verified = verify_artifacts()
    assert len(verified) == 6


def test_packaged_manifests_cover_supported_families() -> None:
    assert all(isinstance(item, FirmwareManifest) for item in KNOWN_REFERENCE_ARTIFACTS)
    assert {item.chip_family for item in KNOWN_REFERENCE_ARTIFACTS} == {
        ChipFamily.ESP32,
        ChipFamily.ESP32_C3,
    }


def test_missing_bundle_data_degrades_instead_of_breaking_import(monkeypatch, tmp_path) -> None:
    """Bundle loading is guarded: a broken bundle degrades, it does not crash."""
    import pytest

    from desktop_app import manifest as manifest_module

    assert manifest_module.manifest_load_error() is None
    monkeypatch.setattr(manifest_module, "default_artifact_dir", lambda: tmp_path)
    with pytest.raises(manifest_module.ManifestValidationError):
        manifest_module._load_packaged_manifests()
