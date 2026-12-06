"""Immutable firmware manifest model for the F3 desktop installer.

Defines the manifest document describing which firmware artifacts belong to
a target chip family, at which flash offsets, with which flash characteristics
and SHA-256 digests.

Design rules:
  * Manifests are immutable once loaded (frozen dataclasses, tuples).
  * Validation is strict; failures raise :class:`ManifestValidationError`.
  * Reference artifacts are compile-verified only, never labelled
    hardware-tested.
  * Packaged manifests and payloads are resolved in source and onefile builds.
"""

from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "ChipFamily",
    "FirmwareImage",
    "FirmwareManifest",
    "ManifestValidationError",
    "load_manifest",
    "manifest_from_dict",
    "FLASH_SIZES_BYTES",
    "KNOWN_REFERENCE_ARTIFACTS",
    "default_artifact_dir",
    "artifact_source_for_manifest",
    "manifest_load_error",
    "lookup_reference",
    "verify_file_sha256",
]


class ManifestValidationError(ValueError):
    """Raised when a manifest document fails validation."""


class ChipFamily:
    """Supported chip family identifiers (stable strings in JSON)."""

    ESP32 = "esp32"
    ESP32_C3 = "esp32c3"
    ALL = frozenset({ESP32, ESP32_C3})

    @classmethod
    def check(cls, value: str) -> str:
        if value not in cls.ALL:
            raise ManifestValidationError(f"unknown chip family: {value!r}")
        return value


FLASH_SIZES_BYTES = {"4MB": 4 * 1024 * 1024, "8MB": 8 * 1024 * 1024, "16MB": 16 * 1024 * 1024}
FLASH_MODES = frozenset({"dio", "qio", "dio40m", "qio80m", "qio120m"})
FLASH_FREQS = frozenset({"40m", "80m", "120m"})
_SHA_LEN = 64


def _req_str(doc: Mapping[str, Any], key: str) -> str:
    value = doc.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ManifestValidationError(f"field {key!r} must be a non-empty string")
    return value


def _req_int(doc: Mapping[str, Any], key: str, lo: int = 0, hi: int | None = None) -> int:
    value = doc.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ManifestValidationError(f"field {key!r} must be an integer")
    if value < lo or (hi is not None and value > hi):
        raise ManifestValidationError(f"field {key!r} out of range")
    return value


def _req_sha(doc: Mapping[str, Any], key: str) -> str:
    value = doc.get(key)
    if not isinstance(value, str) or len(value) != _SHA_LEN:
        raise ManifestValidationError(f"field {key!r} must be a 64-char hex SHA-256")
    try:
        int(value, 16)
    except ValueError as exc:
        raise ManifestValidationError(f"field {key!r} is not hex") from exc
    return value.lower()


def _req_in(doc: Mapping[str, Any], key: str, allowed: Mapping[str, Any]) -> str:
    value = doc.get(key)
    if not isinstance(value, str) or value not in allowed:
        raise ManifestValidationError(f"field {key!r} must be one of: {sorted(allowed)}")
    return value


@dataclass(frozen=True)
class FirmwareImage:
    """One flashable image: file name, flash offset, SHA-256, size."""

    file_name: str
    offset: int
    sha256: str
    size_bytes: int

    def __post_init__(self) -> None:
        if self.offset < 0 or self.offset % 0x1000 != 0:
            raise ManifestValidationError(
                f"offset for {self.file_name!r} must be a non-negative 4 KiB-aligned value"
            )
        if self.size_bytes <= 0:
            raise ManifestValidationError(f"image {self.file_name!r} has invalid size")


@dataclass(frozen=True)
class FirmwareManifest:
    """Immutable description of a complete flashable firmware set."""

    schema: str
    name: str
    version: str
    chip_family: str
    flash_size: str
    flash_mode: str
    flash_freq: str
    images: tuple[FirmwareImage, ...]

    def __post_init__(self) -> None:
        if not self.images:
            raise ManifestValidationError("manifest must contain at least one image")
        offsets = [img.offset for img in self.images]
        if len(set(offsets)) != len(offsets):
            raise ManifestValidationError("image offsets must be unique")
        span = FLASH_SIZES_BYTES.get(self.flash_size)
        if span is not None:
            for img in self.images:
                if img.offset + img.size_bytes > span:
                    raise ManifestValidationError(
                        f"image {img.file_name!r} exceeds declared flash size"
                    )

    def image(self, file_name: str) -> FirmwareImage:
        for img in self.images:
            if img.file_name == file_name:
                return img
        raise KeyError(file_name)


def manifest_from_dict(doc: Mapping[str, Any]) -> FirmwareManifest:
    """Validate a manifest document (dict) and build the immutable object."""

    if not isinstance(doc, Mapping):
        raise ManifestValidationError("manifest must be a JSON object")
    known = {"schema", "name", "version", "chip_family", "flash_size",
             "flash_mode", "flash_freq", "images"}
    unknown = set(doc) - known
    if unknown:
        raise ManifestValidationError(f"unknown fields: {sorted(unknown)}")
    schema = _req_str(doc, "schema")
    if schema != "keyboard-dm/firmware-manifest/1":
        raise ManifestValidationError(f"unsupported schema: {schema!r}")
    name = _req_str(doc, "name")
    version = _req_str(doc, "version")
    family = ChipFamily.check(_req_str(doc, "chip_family"))
    size = _req_in(doc, "flash_size", FLASH_SIZES_BYTES)
    mode = _req_in(doc, "flash_mode", FLASH_MODES)
    freq = _req_in(doc, "flash_freq", FLASH_FREQS)

    raw_images = doc.get("images")
    if not isinstance(raw_images, (list, tuple)) or not raw_images:
        raise ManifestValidationError("field 'images' must be a non-empty array")
    images: list[FirmwareImage] = []
    for entry in raw_images:
        if not isinstance(entry, Mapping):
            raise ManifestValidationError("image entries must be objects")
        img_name = _req_str(entry, "file_name")
        offset = _req_int(entry, "offset")
        digest = _req_sha(entry, "sha256")
        size_bytes = _req_int(entry, "size_bytes", lo=1)
        images.append(FirmwareImage(img_name, offset, digest, size_bytes))

    return FirmwareManifest(schema, name, version, family, size, mode, freq, tuple(images))


def load_manifest(path: str | Path) -> FirmwareManifest:
    """Load and validate a manifest from a JSON file."""

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return manifest_from_dict(data)


def default_artifact_dir() -> Path:
    """Return the bundled artifact root in a checkout or PyInstaller app."""

    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root is not None:
        return Path(bundle_root) / "firmware" / "artifacts"
    return Path(__file__).resolve().parents[1] / "firmware" / "artifacts"


def _load_packaged_manifests() -> tuple[FirmwareManifest, ...]:
    manifest_dir = default_artifact_dir() / "manifests"
    paths = sorted(manifest_dir.glob("kbdm-*.json"))
    if not paths:
        raise ManifestValidationError(
            f"no packaged firmware manifests found in {manifest_dir}"
        )
    return tuple(load_manifest(path) for path in paths)


_MANIFEST_LOAD_ERROR: str | None = None

try:
    KNOWN_REFERENCE_ARTIFACTS: tuple[FirmwareManifest, ...] = _load_packaged_manifests()
except ManifestValidationError as exc:  # missing/unreadable bundle data
    KNOWN_REFERENCE_ARTIFACTS = ()
    _MANIFEST_LOAD_ERROR = str(exc)


def manifest_load_error() -> str | None:
    """Return why the packaged manifests are unavailable, if they are."""

    return _MANIFEST_LOAD_ERROR


def lookup_reference(name: str) -> FirmwareManifest | None:
    """Find a reference artifact manifest by name (e.g. 'kbdm-esp32c3')."""

    for manifest in KNOWN_REFERENCE_ARTIFACTS:
        if manifest.name == name:
            return manifest
    return None


def verify_file_sha256(path: str | Path, expected_sha256: str) -> bool:
    """Return True when the file's SHA-256 equals the expected digest."""

    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest() == expected_sha256.lower()


def artifact_source_for_manifest(
    manifest: FirmwareManifest,
    artifact_dir: str | Path | None = None,
):
    """Return a callable loading verified payload bytes for ``manifest``."""

    root = Path(artifact_dir) if artifact_dir is not None else default_artifact_dir()
    family_dir = root / manifest.chip_family

    def load(file_name: str) -> bytes:
        try:
            image = manifest.image(file_name)
        except KeyError as exc:
            raise FileNotFoundError(
                f"payload {file_name!r} is not listed by {manifest.name}"
            ) from exc
        path = family_dir / file_name
        try:
            data = path.read_bytes()
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"firmware payload is missing: {path}"
            ) from exc
        if len(data) != image.size_bytes:
            raise ValueError(
                f"firmware payload {path} is corrupt: size {len(data)}, "
                f"expected {image.size_bytes}"
            )
        digest = hashlib.sha256(data).hexdigest()
        if digest != image.sha256:
            raise ValueError(
                f"firmware payload {path} is corrupt: SHA-256 {digest}, "
                f"expected {image.sha256}"
            )
        return data

    return load


