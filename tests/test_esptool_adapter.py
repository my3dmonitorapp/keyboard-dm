"""Tests for port detection and esptool adapter (F3-T2)."""

from __future__ import annotations

import os
import subprocess

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from desktop_app.manifest import KNOWN_REFERENCE_ARTIFACTS, ChipFamily
from desktop_app.esptool_adapter import (
    EsptoolChipInfo,
    FlashBackend,
    FlashBackendError,
    FlashDeniedError,
    MockFlashBackend,
    PortInfo,
    RealFlashBackend,
    check_compatibility,
    normalize_chip_family,
)

PORT = PortInfo("/dev/ttyUSB75")
C3 = EsptoolChipInfo(18, "ESP32C3", 4, ("USB_OTG",), 4 * 1024 * 1024, "80m", "dio")
ESP32 = EsptoolChipInfo(0, "ESP32", 0, (), 4 * 1024 * 1024, "80m", "dio")
SMALL = EsptoolChipInfo(18, "ESP32C3", 4, (), 2 * 1024 * 1024, "80m", "dio")


@pytest.fixture
def backend() -> MockFlashBackend:
    b = MockFlashBackend()
    b.add_port(PORT, C3)
    return b


@pytest.fixture
def manifest() -> "object":
    return KNOWN_REFERENCE_ARTIFACTS[1]  # kbdm-esp32c3


class TestPorts:
    def test_port_info_frozen(self) -> None:
        p = PortInfo("/dev/ttyX")
        with pytest.raises(AttributeError):
            p.device = "/other"

    def test_check_compatible_ok(self, manifest: object) -> None:
        assert check_compatibility(C3, manifest) == []

    def test_reject_wrong_chip(self, manifest: object) -> None:
        problems = check_compatibility(ESP32, manifest)
        assert any("chip" in p for p in problems)

    def test_reject_small_flash(self, manifest: object) -> None:
        problems = check_compatibility(SMALL, manifest)
        assert any("smaller" in p for p in problems)


    def test_reject_unsupported_chip(self, manifest: object) -> None:
        problems = check_compatibility(
            EsptoolChipInfo(2, "ESP32S3", 0, (), 4 * 1024 * 1024, "80m", "dio"),
            manifest,
        )
        assert any("unsupported" in pl for pl in problems)


class TestMockBackend:
    def test_chip_info(self, backend: MockFlashBackend) -> None:
        assert backend.chip_info(PORT).chip_name == "ESP32C3"

    def test_unknown_port(self, backend: MockFlashBackend) -> None:
        with pytest.raises(FlashBackendError):
            backend.chip_info(PortInfo("/dev/ttyX"))

    def test_read_empty(self, backend: MockFlashBackend) -> None:
        data = backend.read_flash(PORT, 1024)
        assert data == b"\xff" * 1024  # erased (unwritten) flash reads 0xFF

    def test_write_then_read(self, backend: MockFlashBackend) -> None:
        img = b"\x09\x30\x0d\x0d"
        backend.write_flash(PORT, [(0x0, img)])
        out = backend.read_flash(PORT, 16)
        assert out[:4] == img
        assert out[4:] == b"\xff" * 12

    def test_progress_callback(self, backend: MockFlashBackend) -> None:
        calls: list[tuple[int, int, str]] = []
        backend.write_flash(
            PORT, [(0x0, b"ab"), (0x100, b"cd")],
            progress=lambda done, total, off: calls.append((done, total, off)),
        )
        assert len(calls) == 2
        assert calls[0][:2] == (1, 2)

    def test_overrun_rejected(self, backend: MockFlashBackend) -> None:
        with pytest.raises(FlashBackendError):
            backend.write_flash(PORT, [(4 * 1024 * 1024 - 2, b"abcdef")])

    def test_erase(self, backend: MockFlashBackend) -> None:
        backend.write_flash(PORT, [(0x0, b"\x01" * 64)])
        backend.erase_flash(PORT)
        assert backend.read_flash(PORT, 64) == b"\xff" * 64


class TestRealBackendGate:
    def test_read_only_ok(self) -> None:
        b = RealFlashBackend()
        assert isinstance(b, FlashBackend)  # protocol conformance

    def test_read_flash_denied(self) -> None:
        b = RealFlashBackend()
        with pytest.raises(FlashDeniedError):
            b.read_flash(PORT, 4096)

    def test_write_flash_denied(self) -> None:
        b = RealFlashBackend()
        with pytest.raises(FlashDeniedError):
            b.write_flash(PORT, [(0, b"")])

    def test_erase_flash_denied(self) -> None:
        b = RealFlashBackend()
        with pytest.raises(FlashDeniedError):
            b.erase_flash(PORT)



class FakeRunner:
    def __init__(self, *, stdout: str = "", stderr: str = "", returncode: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, command, **kwargs):
        command = list(command)
        self.calls.append((command, kwargs))
        if "read_flash" in command and self.returncode == 0:
            index = command.index("read_flash")
            size = int(command[index + 2], 0)
            offset = int(command[index + 1], 0)
            with open(command[index + 3], "wb") as handle:
                handle.write(bytes((offset + item) % 256 for item in range(size)))
        return subprocess.CompletedProcess(
            command, self.returncode, self.stdout, self.stderr
        )


FLASH_ID_OUTPUT = """esptool.py v4.8.1
Chip is ESP32-C3 (QFN32) (revision v0.4)
Features: WiFi, BLE, Embedded Flash 4MB
Crystal is 40MHz
Device: 0x6014
Detected flash size: 4MB
Flash mode: dio
"""


class TestRealBackendCommands:
    def test_normalize_real_esptool_names(self) -> None:
        assert normalize_chip_family("ESP32-C3") == ChipFamily.ESP32_C3
        assert normalize_chip_family("ESP32-C3 (QFN32)") == ChipFamily.ESP32_C3
        assert normalize_chip_family("esp32c3") == ChipFamily.ESP32_C3
        assert normalize_chip_family("ESP32") == ChipFamily.ESP32

    def test_flash_id_command_and_parsing(self) -> None:
        runner = FakeRunner(stdout=FLASH_ID_OUTPUT)
        backend = RealFlashBackend(runner=runner)
        info = backend.chip_info(PORT)
        command, kwargs = runner.calls[0]
        assert command[:3] == [os.sys.executable, "-m", "esptool"]
        assert command[-5:] == ["--port", PORT.device, "--chip", "auto", "flash_id"]
        assert kwargs["capture_output"] and kwargs["text"]
        assert info.chip_name == "ESP32-C3 (QFN32)"
        assert info.revision == 4
        assert info.features == ("WiFi", "BLE", "Embedded Flash 4MB")
        assert info.flash_size_bytes == 4 * 1024 * 1024
        assert info.flash_frequency == "40m"
        assert info.flash_mode == "dio"

    def test_offset_read_command_and_bytes(self) -> None:
        runner = FakeRunner()
        backend = RealFlashBackend(runner=runner)
        backend.authorize("test")
        result = backend.read_flash(PORT, 16, offset=0x2000)
        command = runner.calls[0][0]
        index = command.index("read_flash")
        assert command[index + 1:index + 3] == ["0x2000", "0x10"]
        assert result == bytes((0x2000 + item) % 256 for item in range(16))

    def test_write_command_has_all_images_and_flash_parameters(self) -> None:
        runner = FakeRunner()
        progress = []
        backend = RealFlashBackend(runner=runner)
        backend.authorize("test")
        backend.write_flash(
            PORT,
            [(0, b"boot"), (0x10000, b"app")],
            lambda *args: progress.append(args),
            flash_mode="dio",
            flash_freq="80m",
            flash_size="4MB",
        )
        command = runner.calls[0][0]
        assert "erase_flash" not in command and "--erase-all" not in command
        assert command[command.index("write_flash") + 1:command.index("write_flash") + 7] == [
            "--flash_mode", "dio", "--flash_freq", "80m", "--flash_size", "4MB"
        ]
        assert "0x0" in command and "0x10000" in command
        assert [item[:2] for item in progress] == [(1, 2), (2, 2)]

    def test_erase_command(self) -> None:
        runner = FakeRunner()
        backend = RealFlashBackend(runner=runner)
        backend.authorize("test")
        backend.erase_flash(PORT)
        assert runner.calls[0][0][-1] == "erase_flash"

    def test_missing_esptool_error(self) -> None:
        def missing(*args, **kwargs):
            raise FileNotFoundError("python")

        with pytest.raises(FlashBackendError, match="not installed"):
            RealFlashBackend(runner=missing).chip_info(PORT)

        module_missing = FakeRunner(stderr="No module named esptool", returncode=1)
        with pytest.raises(FlashBackendError, match="not installed"):
            RealFlashBackend(runner=module_missing).chip_info(PORT)

    def test_bootloader_no_response_error(self) -> None:
        runner = FakeRunner(stderr="A fatal error occurred: Failed to connect: No serial data received.", returncode=2)
        with pytest.raises(FlashBackendError, match="ROM bootloader") as exc_info:
            RealFlashBackend(runner=runner).chip_info(PORT)
        assert "No serial data received" in str(exc_info.value)

    def test_mid_write_error_is_actionable(self) -> None:
        runner = FakeRunner(stderr="serial link stopped", returncode=2)
        backend = RealFlashBackend(runner=runner)
        backend.authorize("test")
        with pytest.raises(FlashBackendError, match="partially written"):
            backend.write_flash(PORT, [(0, b"boot")])
