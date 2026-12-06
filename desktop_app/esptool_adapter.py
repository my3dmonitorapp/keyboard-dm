"""Port detection and esptool backend adapters (F3-T2).

Abstraction so the installer never talks to esptool or serial ports
directly: everything goes through the :class:`FlashBackend` protocol.
A deterministic mock backend drives all tests; the real subprocess
backend exists but its mutating operations are gated, so they stay
inert until an explicit operator authorization (F4) is provided.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from .manifest import ChipFamily, FLASH_SIZES_BYTES

__all__ = [
    "PortInfo",
    "list_serial_ports",
    "EsptoolChipInfo",
    "check_compatibility",
    "FlashBackend",
    "FlashDeniedError",
    "FlashBackendError",
    "MockFlashBackend",
    "RealFlashBackend",
    "normalize_chip_family",
]


@dataclass(frozen=True)
class PortInfo:
    device: str
    description: str = ""
    manufacturer: str = ""


def list_serial_ports() -> list[PortInfo]:
    """Enumerate USB serial ports (read-only; never opens or resets)."""
    try:
        from serial.tools.list_ports import comports  # type: ignore
    except ImportError:
        return []
    out: list[PortInfo] = []
    for p in comports():
        out.append(PortInfo(p.device, p.description or "", p.manufacturer or ""))
    return out


@dataclass(frozen=True)
class EsptoolChipInfo:
    chip_id: int
    chip_name: str
    revision: int
    features: tuple[str, ...]
    flash_size_bytes: int
    flash_frequency: str
    flash_mode: str


class FlashDeniedError(RuntimeError):
    """Raised when a real (non-mock) flash/erase/backup operation is
    attempted without explicit operator authorization."""


class FlashBackendError(RuntimeError):
    """Raised when the backend fails for other reasons."""


@runtime_checkable
class FlashBackend(Protocol):
    """Abstraction over esptool + serial storage.

    Read-only operations (chip identification, flash characteristic
    query) are always allowed. Mutating operations (write, erase,
    read-back of device flash) are gated in :class:`RealFlashBackend`.
    """

    def chip_info(self, port: PortInfo) -> EsptoolChipInfo: ...
    def read_flash(self, port: PortInfo, size: int, offset: int = 0) -> bytes: ...
    def write_flash(
        self,
        port: PortInfo,
        images: list[tuple[int, bytes]],
        progress: Callable[[int, int, str], None] | None = None,
        flash_mode: str = "dio",
        flash_freq: str = "40m",
        flash_size: str = "4MB",
    ) -> None: ...
    def erase_flash(self, port: PortInfo) -> None: ...


#: esptool chip names / chip IDs -> manifest chip-family strings.
_CHIP_NAME_TO_FAMILY = {
    "esp32": ChipFamily.ESP32,
    "esp32s2": None,  # not supported by this project
    "esp32c2": None,
    "esp32c3": ChipFamily.ESP32_C3,
    "esp32c6": None,
}


def normalize_chip_family(chip_name: str) -> str | None:
    """Return the manifest chip-family string for an esptool chip name,
    or None when the chip is not supported."""
    normalized = re.sub(r"\s*\(.*$", "", chip_name.strip().lower())
    normalized = re.sub(r"[^a-z0-9]", "", normalized)
    return _CHIP_NAME_TO_FAMILY.get(normalized)


def check_compatibility(chip: EsptoolChipInfo, manifest) -> list[str]:
    """Compare a connected chip against a manifest. Empty list = OK."""
    problems: list[str] = []
    family = normalize_chip_family(chip.chip_name)
    if family is None:
        problems.append(f"unsupported chip {chip.chip_name!r}")
        return problems
    if family != manifest.chip_family:
        problems.append(
            f"chip {chip.chip_name} does not match target {manifest.chip_family}"
        )
    required = FLASH_SIZES_BYTES[manifest.flash_size]
    if chip.flash_size_bytes < required:
        problems.append(
            f"chip flash {chip.flash_size_bytes // (1024 * 1024)}MB is smaller "
            f"than required {required // (1024 * 1024)}MB"
        )
    return problems


class MockFlashBackend:
    """Deterministic backend backed by in-memory dict storages.

    Each configured port maps to a (chip_info, bytearray) pair. Writing
    updates the storage; reading returns the current contents.
    """

    def __init__(self) -> None:
        self._ports: dict[str, tuple[EsptoolChipInfo, bytearray]] = {}

    def add_port(
        self, port: PortInfo, chip: EsptoolChipInfo, initial: bytes = b""
    ) -> None:
        self._ports[port.device] = (chip, bytearray(initial))

    def chip_info(self, port: PortInfo) -> EsptoolChipInfo:
        if port.device not in self._ports:
            raise FlashBackendError(f"no such port {port.device!r}")
        return self._ports[port.device][0]

    def read_flash(self, port: PortInfo, size: int, offset: int = 0) -> bytes:
        if port.device not in self._ports:
            raise FlashBackendError(f"no such port {port.device!r}")
        _, storage = self._ports[port.device]
        out = bytearray(b"\xff" * size)
        chunk = bytes(storage[offset:offset + size])
        out[0 : len(chunk)] = chunk
        return bytes(out)  # unwritten flash reads as 0xFF (erased state)

    def write_flash(
        self,
        port: PortInfo,
        images: list[tuple[int, bytes]],
        progress: Callable[[int, int, str], None] | None = None,
        flash_mode: str = "dio",
        flash_freq: str = "40m",
        flash_size: str = "4MB",
    ) -> None:
        if port.device not in self._ports:
            raise FlashBackendError(f"no such port {port.device!r}")
        chip, storage = self._ports[port.device]
        offset_count = 0
        for off, data in images:
            if off + len(data) > chip.flash_size_bytes:
                raise FlashBackendError(
                    f"image at 0x{off:x} overruns flash (size {len(data)})"
                )
            while len(storage) < off + len(data):
                storage.append(0xFF)
            storage[off : off + len(data)] = data
            offset_count += 1
            if progress:
                progress(offset_count, len(images), f"0x{off:x}")

    def erase_flash(self, port: PortInfo) -> None:
        if port.device not in self._ports:
            raise FlashBackendError(f"no such port {port.device!r}")
        chip, storage = self._ports[port.device]
        if len(storage) < chip.flash_size_bytes:
            storage.extend(b"\xff" * (chip.flash_size_bytes - len(storage)))
        for i in range(chip.flash_size_bytes):
            storage[i] = 0xFF


class RealFlashBackend:
    """esptool-backed backend for physical devices.

    Read-only operations (chip_info) are permitted. Mutating operations
    (read_flash, write_flash, erase_flash) are gated: they raise
    :class:`FlashDeniedError` unless :meth:`authorize` was called with
    a token. This gate cannot be bypassed through the normal UI path.
    """

    def __init__(
        self,
        *,
        runner: Callable[..., Any] = subprocess.run,
        command_prefix: tuple[str, ...] | None = None,
        timeout: float = 30.0,
        full_dump_timeout: float = 180.0,
    ) -> None:
        """Create a backend; ``runner`` is injectable for hardware-free tests."""

        self._runner = runner
        self._command_prefix = command_prefix or (sys.executable, "-m", "esptool")
        self._timeout = timeout
        self._full_dump_timeout = full_dump_timeout
        self._authorized: bool = False
        self._auth_token: str | None = None

    def authorize(self, token: str) -> None:
        self._auth_token = token
        self._authorized = True

    def _require_auth(self, op: str) -> None:
        if not self._authorized:
            raise FlashDeniedError(
                f"operation {op!r} requires explicit operator authorization"
            )

    def chip_info(self, port: PortInfo) -> EsptoolChipInfo:
        proc = self._run(
            ["--port", port.device, "--chip", "auto", "flash_id"],
            "identify device",
        )
        output = f"{proc.stdout}\n{proc.stderr}"
        chip_match = re.search(
            r"Chip is\s+(.+?)\s+\(revision\s+v?([0-9.]+)\)$",
            output,
            re.MULTILINE | re.IGNORECASE,
        )
        if chip_match is None:
            chip_match = re.search(r"Chip is\s+(.+)$", output, re.MULTILINE | re.I)
        if chip_match is None:
            raise FlashBackendError("esptool did not report a recognizable chip name")
        chip_name = chip_match.group(1).strip()
        revision_text = (
            chip_match.group(2) if chip_match.lastindex and chip_match.lastindex >= 2 else "0"
        ) or "0"
        revision_digits = revision_text.replace(".", "")
        features_match = re.search(r"^Features:\s*(.+)$", output, re.MULTILINE | re.I)
        features = tuple(
            item.strip() for item in (features_match.group(1).split(",") if features_match else [])
            if item.strip()
        )
        size_match = re.search(r"Detected flash size:\s*([0-9]+)\s*(KB|MB)", output, re.I)
        if size_match is None:
            raise FlashBackendError("esptool did not report the detected flash size")
        multiplier = 1024 if size_match.group(2).upper() == "KB" else 1024 * 1024
        id_match = re.search(r"(?:Chip ID|Device):\s*(0x[0-9a-f]+|[0-9]+)", output, re.I)
        freq_match = re.search(r"(?:Crystal is|Flash frequency:)\s*([0-9]+)\s*MHz", output, re.I)
        mode_match = re.search(r"Flash (?:mode|type(?: set in eFuse)?):\s*([a-z0-9]+)", output, re.I)
        return EsptoolChipInfo(
            int(id_match.group(1), 0) if id_match else 0,
            chip_name,
            int(revision_digits) if revision_digits else 0,
            features,
            int(size_match.group(1)) * multiplier,
            f"{freq_match.group(1)}m" if freq_match else "",
            mode_match.group(1).lower() if mode_match else "",
        )

    def read_flash(self, port: PortInfo, size: int, offset: int = 0) -> bytes:
        self._require_auth("read_flash")
        if size < 0 or offset < 0:
            raise ValueError("flash offset and size must be non-negative")
        with tempfile.TemporaryDirectory(prefix="kbdm-read-") as temp_dir:
            output = Path(temp_dir) / "flash.bin"
            timeout = self._full_dump_timeout if size >= 4 * 1024 * 1024 else self._timeout
            self._run(
                ["--port", port.device, "--chip", "auto", "read_flash",
                 hex(offset), hex(size), str(output)],
                "read flash",
                timeout=timeout,
            )
            try:
                data = output.read_bytes()
            except FileNotFoundError as exc:
                raise FlashBackendError("esptool completed without producing a flash dump") from exc
        if len(data) != size:
            raise FlashBackendError(
                f"flash dump is incomplete: received {len(data)} of {size} bytes"
            )
        return data

    def write_flash(
        self, port: PortInfo, images: list[tuple[int, bytes]],
        progress: Callable[[int, int, str], None] | None = None,
        flash_mode: str = "dio",
        flash_freq: str = "40m",
        flash_size: str = "4MB",
    ) -> None:
        self._require_auth("write_flash")
        with tempfile.TemporaryDirectory(prefix="kbdm-write-") as temp_dir:
            args = ["--port", port.device, "--chip", "auto", "write_flash",
                    "--flash_mode", flash_mode, "--flash_freq", flash_freq,
                    "--flash_size", flash_size]
            for index, (offset, data) in enumerate(images):
                path = Path(temp_dir) / f"image-{index}.bin"
                path.write_bytes(data)
                args.extend((hex(offset), str(path)))
            self._run(args, "write flash", mid_write=True)
        if progress:
            for index, (offset, _) in enumerate(images, start=1):
                progress(index, len(images), f"0x{offset:x}")

    def erase_flash(self, port: PortInfo) -> None:
        self._require_auth("erase_flash")
        self._run(
            ["--port", port.device, "--chip", "auto", "erase_flash"],
            "erase flash",
        )

    def _run(
        self,
        args: list[str],
        operation: str,
        *,
        timeout: float | None = None,
        mid_write: bool = False,
    ) -> Any:
        command = [*self._command_prefix, *args]
        try:
            proc = self._runner(
                command,
                capture_output=True,
                text=True,
                timeout=self._timeout if timeout is None else timeout,
            )
        except (FileNotFoundError, ModuleNotFoundError) as exc:
            raise FlashBackendError(
                "esptool is not installed; install esptool>=4.7,<5 in this environment"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise FlashBackendError(f"esptool timed out while trying to {operation}") from exc
        if proc.returncode == 0:
            return proc
        detail = "\n".join(
            part.strip() for part in (getattr(proc, "stdout", ""), getattr(proc, "stderr", ""))
            if part and part.strip()
        )
        lower = detail.lower()
        if "no module named esptool" in lower:
            reason = "esptool is not installed; install esptool>=4.7,<5 in this environment"
        elif "permission denied" in lower or "access is denied" in lower:
            reason = "permission denied opening the serial port"
        elif "resource busy" in lower or "device or resource busy" in lower:
            reason = "serial port is busy (close other applications using it)"
        elif "no such file" in lower or "could not open port" in lower:
            reason = "serial port is missing or disconnected"
        elif "no serial data received" in lower or "failed to connect" in lower:
            reason = "device did not enter the ROM bootloader (no response)"
        elif mid_write:
            reason = "flash write failed before completion; device may be partially written"
        else:
            reason = f"could not {operation}"
        raise FlashBackendError(f"{reason}: {detail or 'esptool exited with an error'}")
