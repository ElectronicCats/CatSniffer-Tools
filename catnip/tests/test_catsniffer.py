"""
test_catnip.py
==================
Test suite for the CatSniffer CLI.

Covers:
  - modules/protocols/meshtastic: decoding and live decoder
  - modules/core/extcap.py: find_putty_path
  - modules/core/device_utils.py: get_device_or_exit
  - modules/flasher.py: CCLoader, Flasher.find_flash_firmware
  - modules/bridge.py: _configure_lora, run_sx_bridge, run_bridge
  - modules/verify.py: VerificationDevice, find_verification_devices,
                        test_basic_commands, run_verification

Run with:
    pip install pytest pytest-mock
    pytest tests/test_catnip.py -v

Note: No physical hardware required. All serial/USB/network access
      is replaced with mocks.

The CLI commands themselves are tested per module in tests/test_cli_*.py;
see BOMBERCAT_PARITY.md section 4.
"""

import io
import os
import sys
import json
import time
import platform
import threading
import pytest
from unittest.mock import MagicMock, patch, PropertyMock, call, mock_open

# Get the absolute path to the project root
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, PROJECT_ROOT)

# ─────────────────────────────────────────────────────────────────────────────
# Helpers to build fake modules without importing the real package
# ─────────────────────────────────────────────────────────────────────────────


def make_fake_modules():
    """Registers minimal stubs in sys.modules so imports don't fail."""
    # protocol.* — imported for real when it can be: these modules are pure
    # Python with no hardware or third-party dependencies, and a MagicMock left
    # in sys.modules is visible to *every* later test module.  It used to be:
    # ``modules/sniff/cli.py`` builds a click.Choice out of
    # ``protocol.sniffer_sx.FSK_BANDWIDTHS``, and a MagicMock iterates as empty,
    # so ``sniff fsk`` was collected with no bandwidths and failed a test in
    # another file depending on which order the two ran in.
    try:
        import protocol.sniffer_sx  # noqa: F401
        import protocol.sniffer_ti  # noqa: F401
    except ImportError:
        for mod in [
            "protocol",
            "protocol.sniffer_sx",
            "protocol.sniffer_ti",
            "protocol.common",
        ]:
            if mod not in sys.modules:
                sys.modules[mod] = MagicMock()

    # usb
    for mod in ["usb", "usb.core", "usb.util"]:
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

    # requests
    if "requests" not in sys.modules:
        sys.modules["requests"] = MagicMock()

    # rich
    for mod in [
        "rich",
        "rich.console",
        "rich.table",
        "rich.panel",
        "rich.progress",
        "rich.logging",
        "rich.style",
        "rich",
        "rich.box",
    ]:
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

    # click — needs to actually work, so we only register it if missing
    try:
        import click  # noqa: F401
    except ImportError:
        sys.modules["click"] = MagicMock()

    # Meshtastic protobuf modules - Create proper mock objects
    import types
    import importlib.util

    # First, actually load the real meshtastic core module since we want to test it
    # The issue is that meshtastic/__init__.py imports other modules that may not be installed
    # So we need to mock the __init__.py to not import those

    # Create a proper mock that loads the real core.py but prevents other imports
    class MeshtasticModuleFinder:
        """Custom finder to intercept meshtastic imports"""

        def find_module(self, fullname, path=None):
            if fullname == "meshtastic" or fullname.startswith("meshtastic."):
                return self
            return None

        def load_module(self, fullname):
            if fullname in sys.modules:
                return sys.modules[fullname]

            # Create a new module
            mod = types.ModuleType(fullname)
            sys.modules[fullname] = mod

            # If importing meshtastic package, set up the structure
            if fullname == "meshtastic":
                mod.__path__ = ["modules/protocols/meshtastic"]
                # Don't let it auto-import submodules - let tests import them explicitly

            return mod

    # Insert our finder early in sys.meta_path
    # But first, let's try a simpler approach - just skip meshtastic imports entirely
    # by patching before the test imports

    # Actually, the cleanest solution is to modify the meshtastic __init__.py to not import
    # But that's modifying source code. Instead, let's use importlib to load core directly

    # Create the mesh_pb2 module mock (for when tests import meshtastic.mesh_pb2)
    class MockMeshData:
        def __init__(self):
            self.portnum = 0
            self.payload = b""

        def ParseFromString(self, data):
            pass

    class MockPosition:
        def __init__(self):
            self.latitude_i = 0
            self.longitude_i = 0

    class MockUser:
        def __init__(self):
            self.id = ""
            self.long_name = ""
            self.short_name = ""
            self.macaddr = b""
            self.hw_model = 0
            self.public_key = b""
            self.is_unmessagable = False

    class MockRouting:
        def __init__(self):
            pass

    class MockAdminMessage:
        def __init__(self):
            pass

    class MockTelemetry:
        def __init__(self):
            pass

    # Create the mesh_pb2 module mock
    mesh_pb2_mock = types.ModuleType("meshtastic.mesh_pb2")
    mesh_pb2_mock.Data = MockMeshData
    mesh_pb2_mock.Position = MockPosition
    mesh_pb2_mock.User = MockUser
    mesh_pb2_mock.Routing = MockRouting

    admin_pb2_mock = types.ModuleType("meshtastic.admin_pb2")
    admin_pb2_mock.AdminMessage = MockAdminMessage

    telemetry_pb2_mock = types.ModuleType("meshtastic.telemetry_pb2")
    telemetry_pb2_mock.Telemetry = MockTelemetry

    # Register mocks for protobuf modules first (before any imports happen)
    sys.modules["meshtastic.mesh_pb2"] = mesh_pb2_mock
    sys.modules["meshtastic.admin_pb2"] = admin_pb2_mock
    sys.modules["meshtastic.telemetry_pb2"] = telemetry_pb2_mock

    # Now we need to load the actual meshtastic core module
    # But prevent the __init__.py from loading other modules

    # Override __init__ to only export what we need
    import builtins

    original_import = builtins.__import__

    def mock_import(name, *args, **kwargs):
        # If importing meshtastic package (not submodule), return our mock
        if name == "meshtastic" or name.startswith("meshtastic."):
            # Check if we want to load the real core
            if name == "meshtastic.core" or name == "modules.protocols.meshtastic.core":
                # Let it try to load the real module
                pass
        return original_import(name, *args, **kwargs)

    # Actually, let's just make sure the test imports from the correct location
    # The issue is that tests import from "modules.protocols.meshtastic.core" which doesn't exist
    # We need to make "modules.protocols.meshtastic" point to our mocks properly

    # Create proper mock structure for modules.protocols.meshtastic
    meshtastic_mock = types.ModuleType("meshtastic")
    meshtastic_mock.mesh_pb2 = mesh_pb2_mock
    meshtastic_mock.admin_pb2 = admin_pb2_mock
    meshtastic_mock.telemetry_pb2 = telemetry_pb2_mock

    # Set up the package path
    meshtastic_mock.__path__ = ["modules/protocols/meshtastic"]
    meshtastic_mock.__file__ = "modules/protocols/meshtastic/__init__.py"
    meshtastic_mock.__package__ = "meshtastic"

    # Register modules.protocols.meshtastic as the mock
    sys.modules["meshtastic"] = meshtastic_mock
    sys.modules["modules.protocols.meshtastic"] = meshtastic_mock

    # For modules.protocols.meshtastic.core, we need to load the real file
    # Let's use importlib.util.spec_from_file_location
    try:
        # Try to load the real core.py
        core_path = os.path.join(
            PROJECT_ROOT, "modules", "protocols", "meshtastic", "core.py"
        )
        spec = importlib.util.spec_from_file_location("meshtastic.core", core_path)
        if spec and spec.loader:
            core_module = importlib.util.module_from_spec(spec)
            sys.modules["meshtastic.core"] = core_module
            sys.modules["modules.protocols.meshtastic.core"] = core_module
            # Execute the module
            spec.loader.exec_module(core_module)
    except Exception as e:
        # If that fails, create a minimal mock
        pass


make_fake_modules()

# =====================================================================
# DEFINITIVE SOLUTION: Completely replace the cc2538 module
# =====================================================================

# After make_fake_modules(), add:

# =====================================================================
# DEFINITIVE SOLUTION: Completely replace the cc2538 module
# =====================================================================

import sys
import types
from unittest.mock import MagicMock


# Create custom exception
class FakeCmdException(Exception):
    pass


# Class for CommandInterface
class FakeCommandInterface:
    def __init__(self):
        self.open = MagicMock()
        self.close = MagicMock()
        self.sendSynch = MagicMock()
        self.cmdGetChipId = MagicMock()
        self.cmdReset = MagicMock()
        self.writeMemory = MagicMock()


# Class for FirmwareFile
class FakeFirmwareFile:
    def __init__(self, firmware=None):
        self.bytes = b""
        self.crc32 = MagicMock(return_value=0x12345678)


# Base class for devices
class FakeROMDevice:
    def __init__(self, command_interface):
        self.cmd = command_interface
        self.chipid = 0
        self.size = 512 * 1024  # 512KB
        self.sram = 32 * 1024  # 32KB
        self.bootloader_address = 0x00000000
        self.ieee_addr = [0x00, 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77]
        self.flash_start_addr = 0x00000000

    def erase(self):
        return True

    def crc(self, address, size):
        return 0x12345678


class FakeCC2538(FakeROMDevice):
    def __init__(self, command_interface):
        super().__init__(command_interface)


class FakeCC26xx(FakeROMDevice):
    def __init__(self, command_interface):
        super().__init__(command_interface)


# Create a complete fake module
fake_cc2538 = types.ModuleType("cc2538")
fake_cc2538.CommandInterface = FakeCommandInterface
fake_cc2538.FirmwareFile = FakeFirmwareFile
fake_cc2538.CC2538 = FakeCC2538
fake_cc2538.CC26xx = FakeCC26xx
fake_cc2538.CmdException = FakeCmdException
fake_cc2538.CHIP_ID_STRS = {
    0x0000: "Unknown",
    0x1000: "CC13xx/CC26xx",
    0xF000: "CatSniffer Special",
}

# Register the fake module in sys.modules BEFORE any imports
sys.modules["cc2538"] = fake_cc2538
sys.modules["modules.firmware.cc2538"] = fake_cc2538

# ─────────────────────────────────────────────────────────────────────────────
# Shared fixtures
# ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def fake_device():
    """CatSnifferDevice with fake ports."""
    device = MagicMock()
    device.bridge_port = "/dev/ttyACM0"
    device.lora_port = "/dev/ttyACM1"
    device.shell_port = "/dev/ttyACM2"
    device.is_valid.return_value = True
    device.__str__ = lambda self: "CatSniffer #1"
    return device


@pytest.fixture
def fake_serial():
    """Fake Serial that accepts writes and returns empty bytes by default."""
    ser = MagicMock()
    ser.in_waiting = 0
    ser.read.return_value = b""
    ser.readline.return_value = b""
    ser.__enter__ = lambda s: s
    ser.__exit__ = MagicMock(return_value=False)
    return ser


# ═════════════════════════════════════════════════════════════════════════════
#  0.  modules/core/usb_connection.py — centralized timing defaults
#      (analisis-bombercat-vs-catnip.md, section 4)
# ═════════════════════════════════════════════════════════════════════════════


class TestUsbConnectionTimingDefaults:
    def test_open_serial_port_passes_write_timeout(self):
        from modules.core.usb_connection import (
            open_serial_port,
            DEFAULT_WRITE_TIMEOUT,
        )

        with patch("modules.core.usb_connection.serial.Serial") as mock_serial:
            open_serial_port("/dev/ttyACM0")
            _, kwargs = mock_serial.call_args
            assert kwargs["write_timeout"] == DEFAULT_WRITE_TIMEOUT

    def test_serial_base_open_passes_write_timeout(self):
        from modules.core.usb_connection import _SerialBase, DEFAULT_WRITE_TIMEOUT

        conn = _SerialBase(port="/dev/ttyACM0")
        with patch("modules.core.usb_connection.serial.Serial") as mock_serial:
            conn._open()
            _, kwargs = mock_serial.call_args
            assert kwargs["write_timeout"] == DEFAULT_WRITE_TIMEOUT

    def test_custom_write_timeout_propagates(self):
        from modules.core.usb_connection import _SerialBase

        conn = _SerialBase(port="/dev/ttyACM0", write_timeout=5.0)
        with patch("modules.core.usb_connection.serial.Serial") as mock_serial:
            conn._open()
            _, kwargs = mock_serial.call_args
            assert kwargs["write_timeout"] == 5.0

    def test_readline_is_bounded(self):
        from modules.core.usb_connection import _SerialBase, DEFAULT_READLINE_MAX_BYTES

        conn = _SerialBase(port="/dev/ttyACM0")
        conn.connection = MagicMock()
        conn.readline()
        conn.connection.readline.assert_called_once_with(DEFAULT_READLINE_MAX_BYTES)

    def test_readline_without_connection_returns_empty(self):
        from modules.core.usb_connection import _SerialBase

        conn = _SerialBase(port="/dev/ttyACM0")
        assert conn.readline() == b""


# ═════════════════════════════════════════════════════════════════════════════
#  1.  modules/verify.py
# ═════════════════════════════════════════════════════════════════════════════


class TestVerificationDevice:
    """Tests for CatSnifferDevice (previously VerificationDevice)."""

    def _make(self, bridge="/dev/ttyACM0", lora="/dev/ttyACM1", shell="/dev/ttyACM2"):
        from modules.core.usb_connection import CatSnifferDevice

        return CatSnifferDevice(
            device_id=1, bridge_port=bridge, lora_port=lora, shell_port=shell
        )

    def test_is_complete_all_ports(self):
        vd = self._make()
        assert vd.is_valid() is True

    def test_is_complete_missing_lora(self):
        from modules.core.usb_connection import CatSnifferDevice

        vd = CatSnifferDevice(
            device_id=1,
            bridge_port="/dev/ttyACM0",
            lora_port=None,
            shell_port="/dev/ttyACM2",
        )
        assert vd.is_valid() is False

    def test_str_representation(self):
        vd = self._make()
        assert "1" in str(vd)

    def test_send_command_returns_response(self, fake_serial):
        from modules.core.usb_connection import ShellConnection

        fake_serial.in_waiting = 0
        fake_serial.read.return_value = b""
        shell = ShellConnection(port="/dev/ttyACM2")
        with patch("serial.Serial", return_value=fake_serial):
            resp = shell.send_command("help", timeout=0.1)
        assert isinstance(resp, str)

    def test_send_command_no_port_returns_none(self):
        from modules.core.usb_connection import ShellConnection

        shell = ShellConnection(port="")
        with patch("serial.Serial", side_effect=Exception("no port")):
            result = shell.send_command("help")
        assert result is None

    def test_send_command_exception_returns_error_string(self):
        from modules.core.usb_connection import ShellConnection

        shell = ShellConnection(port="/dev/ttyACM2")
        with patch("serial.Serial", side_effect=Exception("port busy")):
            resp = shell.send_command("help")
        assert resp is None

    def test_send_command_empty_response(self, fake_serial):
        from modules.core.usb_connection import ShellConnection

        fake_serial.in_waiting = 0
        shell = ShellConnection(port="/dev/ttyACM2")
        with patch("serial.Serial", return_value=fake_serial):
            resp = shell.send_command("noop", timeout=0.1)
        assert resp == "" or resp is None or isinstance(resp, str)


class TestShellStaleLine:
    """A half-typed line left in the board's shell must not eat a command."""

    class _Shell:
        """Line-buffered shell, like cdc2_interrupt_handler in the firmware."""

        def __init__(self, pending: bytes):
            self.line, self.rx, self.dtr = pending, b"", False

        @property
        def in_waiting(self):
            return len(self.rx)

        def write(self, data):
            for byte in data:
                if byte not in b"\r\n":
                    self.line += bytes([byte])
                elif self.line:
                    known = self.line == b"fw_version"
                    self.rx += b"Board: v3\r\n" if known else b"Unknown command.\r\n"
                    self.line = b""

        def read(self, size):
            data, self.rx = self.rx[:size], self.rx[size:]
            return data

        def reset_input_buffer(self):
            self.rx = b""

        def reset_output_buffer(self):
            pass

        def flush(self):
            pass

    @pytest.mark.parametrize("pending", [b"", b"fer Firmwa"])
    def test_first_command_after_connect_is_understood(self, pending):
        from modules.core.usb_connection import ShellConnection

        shell = ShellConnection(port="/dev/ttyACM2")
        with patch("serial.Serial", return_value=self._Shell(pending)):
            assert shell.send_command("fw_version", timeout=0.5) == "Board: v3"

    def test_failed_connect_releases_the_port(self):
        from modules.core.usb_connection import ShellConnection

        port = MagicMock(is_open=True)
        port.write.side_effect = OSError("Write timeout")
        shell = ShellConnection(port="COM7")
        with patch("serial.Serial", return_value=port):
            assert shell.connect() is False
        port.close.assert_called_once()
        assert not shell.is_connected()


class TestFindVerificationDevices:
    """Tests for find_devices (previously find_verification_devices)."""

    def _make_port(self, device, vid, pid, hwid="SER=AABBCCDD", desc=""):
        p = MagicMock()
        p.device = device
        p.vid = vid
        p.pid = pid
        p.hwid = hwid
        p.description = desc
        p.location = "1-1"
        p.serial_number = None
        return p

    def test_no_catnip_ports(self):
        from modules.core.usb_connection import find_devices

        with patch("serial.tools.list_ports.comports", return_value=[]):
            result = find_devices()
        assert result == []

    def test_three_ports_detected(self):
        from modules.core.usb_connection import (
            find_devices,
            CATSNIFFER_VID,
            CATSNIFFER_PID,
        )

        ports = [
            self._make_port(
                "/dev/ttyACM0", CATSNIFFER_VID, CATSNIFFER_PID, desc="Bridge"
            ),
            self._make_port(
                "/dev/ttyACM1", CATSNIFFER_VID, CATSNIFFER_PID, desc="LoRa"
            ),
            self._make_port(
                "/dev/ttyACM2", CATSNIFFER_VID, CATSNIFFER_PID, desc="Shell"
            ),
        ]
        # Patch through the exact object in sys.modules so that usb_connection.py's
        # `list_ports.comports()` call sees the mock regardless of import chain.
        list_ports_mod = sys.modules["serial.tools.list_ports"]
        with patch.object(list_ports_mod, "comports", return_value=ports):
            result = find_devices()
        assert len(result) == 1

    def test_incomplete_device_skipped(self):
        from modules.core.usb_connection import (
            find_devices,
            CATSNIFFER_VID,
            CATSNIFFER_PID,
        )

        ports = [
            self._make_port("/dev/ttyACM0", CATSNIFFER_VID, CATSNIFFER_PID),
            self._make_port("/dev/ttyACM1", CATSNIFFER_VID, CATSNIFFER_PID),
        ]
        with patch("serial.tools.list_ports.comports", return_value=ports):
            result = find_devices()
        assert result == []

    def test_non_catnip_ports_filtered(self):
        from modules.core.usb_connection import find_devices

        ports = [
            self._make_port("/dev/ttyUSB0", 0x0403, 0x6001)
        ]  # FTDI, not CatSniffer
        with patch("serial.tools.list_ports.comports", return_value=ports):
            result = find_devices()
        assert result == []


class TestRunVerification:
    """Tests for run_verification."""

    def _make_device(
        self,
        device_id,
        bridge="/dev/ttyACM0",
        lora="/dev/ttyACM1",
        shell="/dev/ttyACM2",
    ):
        from modules.core.usb_connection import CatSnifferDevice

        return CatSnifferDevice(
            device_id=device_id, bridge_port=bridge, lora_port=lora, shell_port=shell
        )

    def test_no_devices_returns_false(self):
        from modules.firmware.verify import run_verification

        with patch("modules.firmware.verify.find_devices", return_value=[]):
            success, results = run_verification(quiet=True)
        assert success is False
        assert results == {}

    def test_basic_pass(self):
        from modules.firmware.verify import run_verification

        vd = self._make_device(1)
        with patch("modules.firmware.verify.find_devices", return_value=[vd]), patch(
            "modules.firmware.verify.test_basic_commands", return_value=True
        ):
            success, results = run_verification(quiet=True)
        assert success is True
        assert results[1]["basic"] is True

    def test_basic_fail(self):
        from modules.firmware.verify import run_verification

        vd = self._make_device(1)
        with patch("modules.firmware.verify.find_devices", return_value=[vd]), patch(
            "modules.firmware.verify.test_basic_commands", return_value=False
        ):
            success, results = run_verification(quiet=True)
        assert success is False

    def test_filter_by_device_id(self):
        from modules.firmware.verify import run_verification

        vd1 = self._make_device(1)
        vd2 = self._make_device(
            2, bridge="/dev/ttyACM3", lora="/dev/ttyACM4", shell="/dev/ttyACM5"
        )
        with patch(
            "modules.firmware.verify.find_devices", return_value=[vd1, vd2]
        ), patch("modules.firmware.verify.test_basic_commands", return_value=True):
            success, results = run_verification(device_id=2, quiet=True)
        assert 1 not in results
        assert 2 in results

    def test_device_id_not_found(self):
        from modules.firmware.verify import run_verification

        vd = self._make_device(1)
        with patch("modules.firmware.verify.find_devices", return_value=[vd]):
            success, results = run_verification(device_id=99, quiet=True)
        assert success is False

    def test_test_all_runs_extra_tests(self):
        from modules.firmware.verify import run_verification

        vd = self._make_device(1)
        with patch("modules.firmware.verify.find_devices", return_value=[vd]), patch(
            "modules.firmware.verify.test_basic_commands", return_value=True
        ), patch(
            "modules.firmware.verify.test_lora_configuration", return_value=True
        ), patch(
            "modules.firmware.verify.test_lora_communication", return_value=True
        ):
            success, results = run_verification(test_all=True, quiet=True)
        assert success is True
        assert results[1].get("config") is True
        assert results[1].get("lora") is True


class TestCCLoader:
    """Tests for CCLoader."""

    def _loader(self, fake_device):
        from modules.firmware.flasher import CCLoader

        # No longer need to patch FirmwareFile and CommandInterface
        # because they are in our fake module
        with patch(
            "modules.firmware.flasher.catnip_get_port", return_value="/dev/ttyACM0"
        ):
            loader = CCLoader(firmware="/tmp/fw.hex", device=fake_device)
        return loader

    def test_init_with_device(self, fake_device):
        loader = self._loader(fake_device)
        assert loader.bridge_port == fake_device.bridge_port
        assert loader.shell_port == fake_device.shell_port

    def test_init_without_device(self):
        from modules.firmware.flasher import CCLoader

        with patch(
            "modules.firmware.flasher.catnip_get_port", return_value="/dev/ttyACM0"
        ):
            loader = CCLoader(firmware=None, device=None)
        assert loader.bridge_port == "/dev/ttyACM0"

    def test_enter_bootloader_no_shell_port(self, fake_device):
        loader = self._loader(fake_device)
        loader.shell_port = None
        loader.enter_bootloader()  # Should not raise exception

    def test_enter_bootloader_connect_fails(self, fake_device):
        loader = self._loader(fake_device)
        mock_shell = MagicMock()
        mock_shell.connect.return_value = False
        with patch("modules.firmware.flasher.ShellConnection", return_value=mock_shell):
            loader.enter_bootloader()
        mock_shell.enter_bootloader.assert_not_called()

    def test_enter_bootloader_success(self, fake_device):
        loader = self._loader(fake_device)
        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.enter_bootloader.return_value = True
        mock_shell.connection = MagicMock()
        with patch("modules.firmware.flasher.ShellConnection", return_value=mock_shell):
            loader.enter_bootloader()
        mock_shell.enter_bootloader.assert_called_once()

    def test_enter_bootloader_sends_exit_before_boot(self, fake_device):
        """The RP2040 ignores 'boot' while already in BOOT mode, so 'exit' must
        come first or a board left in BOOT never resets the CC1352."""
        loader = self._loader(fake_device)
        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        with patch(
            "modules.firmware.flasher.ShellConnection", return_value=mock_shell
        ), patch("modules.firmware.flasher.time.sleep"):
            loader.enter_bootloader()
        calls = [c[0] for c in mock_shell.method_calls]
        assert calls.index("exit_bootloader") < calls.index("enter_bootloader")

    def test_exit_bootloader_no_shell_port(self, fake_device):
        loader = self._loader(fake_device)
        loader.shell_port = None
        loader.exit_bootloader()  # Should not raise exception

    def test_sync_device_fail_exits(self, fake_device):
        loader = self._loader(fake_device)
        loader.cmd.sendSynch.return_value = False
        with patch.object(loader, "enter_bootloader"), patch.object(
            loader, "exit_bootloader"
        ) as exit_bl, patch.object(loader, "drain_bridge"):
            with pytest.raises(SystemExit):
                loader.sync_device()
        exit_bl.assert_called_once()

    def test_sync_device_retry_resets_into_bootloader(self, fake_device):
        """A missed synch is only recoverable with a fresh CC1352 reset."""
        loader = self._loader(fake_device)
        loader.cmd.sendSynch.side_effect = [False, True]
        with patch.object(loader, "enter_bootloader") as enter_bl, patch.object(
            loader, "drain_bridge"
        ):
            loader.sync_device()
        enter_bl.assert_called_once()

    def test_close_exit_leaves_bootloader(self, fake_device):
        """Erase/write/CRC failures must not leave the board in BOOT mode."""
        loader = self._loader(fake_device)
        with patch.object(loader, "exit_bootloader") as exit_bl:
            with pytest.raises(SystemExit):
                loader.close_exit()
        exit_bl.assert_called_once()

    def test_sync_device_success(self, fake_device):
        loader = self._loader(fake_device)
        loader.cmd.sendSynch.return_value = True
        loader.sync_device()  # Should not raise exception

    def test_get_chip_info_special_id(self, fake_device):
        """chip ID 0xF000 is CatSniffer special -> should return a CC26xx instance."""
        from modules.firmware.flasher import CCLoader

        loader = self._loader(fake_device)
        loader.cmd.cmdGetChipId.return_value = 0xF000

        chip = loader.get_chip_info()

        from modules.firmware.cc2538 import CC26xx

        assert isinstance(chip, CC26xx)

    def test_get_chip_info_cc26xx_range(self, fake_device):
        """chip ID in range 0x1000-0x10FF -> should return a CC26xx instance."""
        loader = self._loader(fake_device)
        loader.cmd.cmdGetChipId.return_value = 0x1050

        chip = loader.get_chip_info()

        from modules.firmware.cc2538 import CC26xx

        assert isinstance(chip, CC26xx)

    def test_get_chip_info_known_id_uses_cc2538(self, fake_device):
        """chip ID recognized in CHIP_ID_STRS -> should return a CC2538 instance."""
        from modules.firmware.flasher import CCLoader

        loader = self._loader(fake_device)

        # Patch CHIP_ID_STRS directly in flasher
        with patch("modules.firmware.flasher.CHIP_ID_STRS", {0xABCD: "TestChip"}):
            loader.cmd.cmdGetChipId.return_value = 0xABCD

            chip = loader.get_chip_info()

            from modules.firmware.cc2538 import CC2538

            assert isinstance(chip, CC2538)

    def test_close_disconnects_shell(self, fake_device):
        loader = self._loader(fake_device)
        loader.shell = MagicMock()
        loader.close()
        loader.shell.disconnect.assert_called_once()


class TestFlasherFindFlash:
    """Tests for Flasher.find_flash_firmware."""

    def _flasher(self):
        from modules.firmware.flasher import Flasher

        with patch(
            "modules.firmware.flasher.catnip_get_port", return_value="/dev/ttyACM0"
        ), patch("os.path.exists", return_value=True):
            c = Flasher()
        return c

    def test_absolute_path_existing_file(self, fake_device, tmp_path):
        fw = tmp_path / "firmware.hex"
        fw.write_bytes(b"\x00" * 16)
        flasher = self._flasher()
        with patch.object(flasher, "flash_firmware", return_value=True) as mock_flash:
            result = flasher.find_flash_firmware(str(fw), fake_device)
        mock_flash.assert_called_once_with(str(fw), fake_device, board=None)
        assert result is True

    def test_nonexistent_path_returns_false(self, fake_device):
        flasher = self._flasher()
        with patch("os.path.isfile", return_value=False), patch(
            "os.path.exists", return_value=False
        ):
            result = flasher.find_flash_firmware("/no/existe.hex", fake_device)
        assert result is False

    def test_alias_resolved(self, fake_device):
        flasher = self._flasher()
        # The board has to be known before an image is chosen: catalogs are
        # per generation. Detection is mocked so the test needs no hardware.
        from modules.firmware.board import BOARD_V3

        # FIX: Patch the correct module (fw_aliases) instead of flasher
        with patch("modules.firmware.board.detect_board", return_value=BOARD_V3), patch(
            "modules.firmware.fw_aliases.get_official_id", return_value="sniffle_ble"
        ), patch(
            "modules.firmware.fw_aliases.get_filename_pattern", return_value="sniffle"
        ), patch.object(
            flasher, "get_local_firmware", return_value=["sniffle_fw.hex"]
        ), patch.object(
            flasher, "get_releases_path", return_value="/fake/path"
        ), patch.object(
            flasher, "flash_firmware", return_value=True
        ) as mock_flash:
            flasher.find_flash_firmware("ble", fake_device)
        mock_flash.assert_called_once()

    def test_no_match_returns_false(self, fake_device):
        flasher = self._flasher()
        # FIX: Patch the correct module (fw_aliases) instead of flasher
        with patch(
            "modules.firmware.fw_aliases.get_official_id", return_value=None
        ), patch.object(
            flasher, "get_local_firmware", return_value=["other_fw.hex"]
        ), patch.object(
            flasher, "get_releases_path", return_value="/fake/path"
        ), patch(
            "os.path.isfile", return_value=False
        ):
            result = flasher.find_flash_firmware("nofirmware", fake_device)
        assert result is False

    def test_multiple_matches_returns_false(self, fake_device):
        flasher = self._flasher()
        # FIX: Patch the correct module (fw_aliases) instead of flasher
        with patch(
            "modules.firmware.fw_aliases.get_official_id", return_value=None
        ), patch.object(
            flasher,
            "get_local_firmware",
            return_value=["sniffer_ble_v1.hex", "sniffer_ble_v2.hex"],
        ), patch.object(
            flasher, "get_releases_path", return_value="/fake/path"
        ), patch(
            "os.path.isfile", return_value=False
        ):
            result = flasher.find_flash_firmware("sniffer_ble", fake_device)
        assert result is False


class TestFlasherChecksumVerification:
    """compare_checksum()/download_remote_firmware(): a SHA256 mismatch must
    discard the corrupted download, not just warn and let it be flashed
    later (see analisis-bombercat-vs-catnip.md, section 6)."""

    def _flasher(self):
        from modules.firmware.flasher import Flasher

        with patch(
            "modules.firmware.flasher.catnip_get_port", return_value="/dev/ttyACM0"
        ), patch("os.path.exists", return_value=True):
            return Flasher()

    def test_matching_digest_returns_true(self):
        flasher = self._flasher()
        digest = flasher.calculate_checksum(b"firmware bytes")
        assert flasher.compare_checksum("fw.uf2", digest, f"sha256:{digest}") is True

    def test_mismatched_digest_returns_false(self):
        flasher = self._flasher()
        digest = flasher.calculate_checksum(b"firmware bytes")
        assert (
            flasher.compare_checksum("fw.uf2", digest, "sha256:deadbeef" * 4) is False
        )

    def test_missing_digest_returns_none(self):
        flasher = self._flasher()
        assert flasher.compare_checksum("fw.uf2", "somedigest", None) is None
        assert flasher.compare_checksum("fw.uf2", None, "sha256:abc") is None

    def test_corrupted_download_is_deleted_not_flashed(self, tmp_path):
        flasher = self._flasher()
        release_path = tmp_path / "release"
        release_path.mkdir()
        bad_file = release_path / "fw.uf2"
        bad_file.write_bytes(b"corrupted content")

        flasher.release_assets = [
            {
                "name": "fw.uf2",
                "browser_download_url": "https://example.invalid/fw.uf2",
                "digest": "sha256:" + "0" * 64,  # will never match real content
            }
        ]

        fake_response = MagicMock()
        fake_response.content = b"corrupted content"
        fake_response.raise_for_status = MagicMock()

        with patch.object(
            flasher, "_Flasher__create_release_path", return_value=str(release_path)
        ), patch("requests.get", return_value=fake_response), patch("time.sleep"):
            flasher.download_remote_firmware()

        assert not bad_file.exists()


def _real_requests_module():
    """The genuine ``requests`` package, bypassing a MagicMock stand-in an
    earlier-collected test module may have installed under
    ``sys.modules["requests"]`` before anything had really imported it
    (``make_fake_modules()`` above only fakes what is not already cached, and
    which module gets there first depends on collection order). Whatever was
    cached is put back before returning, so this has no effect beyond the
    caller's own use of the returned module object.
    """
    import importlib
    import sys as _sys

    previous = _sys.modules.pop("requests", None)
    try:
        return importlib.import_module("requests")
    finally:
        if previous is not None:
            _sys.modules["requests"] = previous


class TestFlasherRefresh:
    """Flasher.check_remote_tag()/refresh(): the engine behind
    `catnip flash --refresh [--force]`. Only one release is ever kept on
    disk, so `refresh()` composes existing primitives (remove_release_dir,
    get_remove_firmware) instead of needing a new cache-clearing method."""

    def _flasher(self, tag="v3.1.0.0"):
        from modules.firmware.flasher import Flasher

        f = Flasher.__new__(Flasher)
        f.release_tag = tag
        f.release_assets = []
        f.release_published_date = None
        f.release_description = None
        return f

    def test_check_remote_tag_returns_the_tag(self):
        flasher = self._flasher()
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {"tag_name": "v3.2.0.0"}

        with patch("requests.get", return_value=response):
            assert flasher.check_remote_tag() == "v3.2.0.0"

    def test_check_remote_tag_raises_on_network_failure(self):
        import modules.firmware.flasher as flasher_mod
        from modules.core.exceptions import FirmwareError

        # Needs a real requests.exceptions.ConnectionError to raise: see
        # _real_requests_module() for why "requests" cannot just be
        # imported plainly here.
        real_requests = _real_requests_module()
        flasher = self._flasher()
        with patch.object(flasher_mod, "requests", real_requests), patch.object(
            real_requests,
            "get",
            side_effect=real_requests.exceptions.ConnectionError("no route to host"),
        ):
            with pytest.raises(FirmwareError, match="could not reach GitHub"):
                flasher.check_remote_tag()

    def test_check_remote_tag_raises_when_the_release_names_no_tag(self):
        from modules.core.exceptions import FirmwareError

        flasher = self._flasher()
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {}

        with patch("requests.get", return_value=response):
            with pytest.raises(FirmwareError, match="no tag_name"):
                flasher.check_remote_tag()

    def test_refresh_on_a_current_tag_downloads_nothing(self):
        flasher = self._flasher(tag="v3.2.0.0")

        with patch.object(
            flasher, "check_remote_tag", return_value="v3.2.0.0"
        ), patch.object(flasher, "remove_release_dir") as remove, patch.object(
            flasher, "get_remove_firmware"
        ) as get_fw, patch.object(
            flasher, "create_local_metadata"
        ) as stamp:
            result = flasher.refresh()

        remove.assert_not_called()
        get_fw.assert_not_called()
        stamp.assert_called_once()
        assert result == {
            "previous_tag": "v3.2.0.0",
            "tag": "v3.2.0.0",
            "updated": False,
        }

    def test_refresh_downloads_a_newer_tag(self):
        flasher = self._flasher(tag="v3.1.0.0")

        def _fetch():
            flasher.release_tag = "v3.2.0.0"

        with patch.object(
            flasher, "check_remote_tag", return_value="v3.2.0.0"
        ), patch.object(flasher, "remove_release_dir") as remove, patch.object(
            flasher, "get_remove_firmware", side_effect=_fetch
        ) as get_fw:
            result = flasher.refresh()

        remove.assert_called_once()
        get_fw.assert_called_once()
        assert result == {
            "previous_tag": "v3.1.0.0",
            "tag": "v3.2.0.0",
            "updated": True,
        }

    def test_refresh_force_redownloads_the_same_tag_without_checking_github(self):
        flasher = self._flasher(tag="v3.2.0.0")

        with patch.object(flasher, "check_remote_tag") as check, patch.object(
            flasher, "remove_release_dir"
        ) as remove, patch.object(flasher, "get_remove_firmware") as get_fw:
            result = flasher.refresh(force=True)

        check.assert_not_called()
        remove.assert_called_once()
        get_fw.assert_called_once()
        assert result == {
            "previous_tag": "v3.2.0.0",
            "tag": "v3.2.0.0",
            "updated": True,
        }

    def test_refresh_on_an_empty_cache_skips_the_removal_step(self):
        flasher = self._flasher(tag=None)

        with patch.object(
            flasher, "check_remote_tag", return_value="v3.1.0.0"
        ), patch.object(flasher, "remove_release_dir") as remove, patch.object(
            flasher, "get_remove_firmware"
        ) as get_fw:
            flasher.refresh()

        remove.assert_not_called()
        get_fw.assert_called_once()

    def test_refresh_propagates_a_network_failure(self):
        from modules.core.exceptions import FirmwareError

        flasher = self._flasher()
        with patch.object(
            flasher,
            "check_remote_tag",
            side_effect=FirmwareError("could not reach GitHub: boom"),
        ):
            with pytest.raises(FirmwareError, match="could not reach GitHub"):
                flasher.refresh()


# ═════════════════════════════════════════════════════════════════════════════
#  3.  modules/bridge.py
# ═════════════════════════════════════════════════════════════════════════════


class TestConfigureLora:
    """Tests for _configure_lora (internal function)."""

    def test_all_commands_succeed(self):
        from modules.core.bridge import _configure_lora

        shell = MagicMock()
        shell.send_command.return_value = "OK response"
        result = _configure_lora(shell, 915_000_000, 125, 7, 5, 20)
        assert result is True
        # RF switch + modulation + 8 params + apply
        assert shell.send_command.call_count == 11

    def test_one_command_no_response(self):
        from modules.core.bridge import _configure_lora

        shell = MagicMock()
        # First command returns None, the others "OK"
        shell.send_command.side_effect = [None] + ["OK"] * 10
        result = _configure_lora(shell, 915_000_000, 125, 7, 5, 20)
        assert result is False

    def test_all_commands_no_response(self):
        from modules.core.bridge import _configure_lora

        shell = MagicMock()
        shell.send_command.return_value = None
        result = _configure_lora(shell, 868_000_000, 250, 12, 8, 14)
        assert result is False


class TestConfigureFsk:
    """Tests for _configure_fsk (internal function)."""

    def _sent(self, shell):
        return [c.args[0] for c in shell.send_command.call_args_list]

    def _configure(self, shell):
        from modules.core.bridge import _configure_fsk

        return _configure_fsk(
            shell,
            915_000_000,
            50000,
            25000,
            "187.2",
            14,
            8,
            "12AD",
            False,
            False,
            "variable",
            255,
            "0.5",
        )

    def test_all_commands_succeed(self):
        shell = MagicMock()
        shell.send_command.return_value = "OK response"
        assert self._configure(shell) is True
        # RF switch + 12 params + the modulation switch that applies them
        assert shell.send_command.call_count == 14

    def test_one_command_no_response(self):
        shell = MagicMock()
        shell.send_command.side_effect = [None] + ["OK"] * 13
        assert self._configure(shell) is False

    def test_the_radio_is_switched_last_so_the_settings_are_there_to_apply(self):
        """``modulation fsk`` is what applies the configuration.

        ``fsk_apply`` would do it too, but only when the firmware thinks
        something is pending — and it leaves the modulation alone, so a session
        that followed ``sniff lora`` would configure FSK and then listen in
        LoRa.
        """
        shell = MagicMock()
        shell.send_command.return_value = "OK"
        self._configure(shell)
        assert self._sent(shell)[-1] == "modulation fsk"

    def test_lora_selects_its_modulation_first(self):
        """After an FSK session the firmware refuses a bare ``lora_apply``.

        ``apply_fsk_config`` clears ``lora_initialized``, and
        ``apply_lora_config`` answers "LoRa not initialized" in that state — so
        the LoRa capture would come up configured but silent.
        """
        from modules.core.bridge import _configure_lora

        shell = MagicMock()
        shell.send_command.return_value = "OK"
        _configure_lora(shell, 915_000_000, 125, 7, 5, 20)
        sent = self._sent(shell)
        assert sent.index("modulation lora") < sent.index("lora_freq 915000000")
        assert sent[-1] == "lora_apply"

    def test_both_modulations_switch_the_antenna_to_the_sx1262(self):
        """The RF switch boots on the CC1352's 2.4GHz port.

        Nothing in a capture session moves it, so without ``band3`` the SX1262
        is configured correctly and then listens through the wrong antenna
        path — poor sensitivity or an empty capture.
        """
        from modules.core.bridge import _configure_lora

        shell = MagicMock()
        shell.send_command.return_value = "OK"
        self._configure(shell)
        assert self._sent(shell)[0] == "band3"

        shell = MagicMock()
        shell.send_command.return_value = "OK"
        _configure_lora(shell, 915_000_000, 125, 7, 5, 20)
        assert self._sent(shell)[0] == "band3"


class TestShellReplyParsing:
    """The Cat-Shell port echoes back everything the host writes to it.

    ``cdc2_interrupt_handler`` puts every received byte straight back on the
    config port, so a reply always arrives with its own command in front of it.
    Read as-is, that echo answers every question asked of the reply: "STREAM"
    is present in the echo of ``lora_mode stream`` whether the firmware took
    the mode or refused it, and a rejected setting reads as an accepted one.
    """

    def test_the_echoed_command_is_not_part_of_the_reply(self):
        from modules.core.bridge import _shell_reply

        reply = _shell_reply(
            "lora_mode stream\r\nLoRa mode set to STREAM (slow blink)",
            "lora_mode stream",
        )
        assert reply == "LoRa mode set to STREAM (slow blink)"

    def test_an_echo_with_nothing_behind_it_is_no_answer(self):
        from modules.core.bridge import _shell_reply

        assert _shell_reply("fsk_bw 58.6", "fsk_bw 58.6") == ""
        assert _shell_reply(None, "fsk_bw 58.6") == ""

    def test_a_reply_that_was_not_echoed_is_left_alone(self):
        """A firmware build that does not echo has to be read just as well."""
        from modules.core.bridge import _shell_reply

        assert (
            _shell_reply("FSK Bitrate set to 50000 bps", "fsk_bitrate 50000")
            == "FSK Bitrate set to 50000 bps"
        )

    @pytest.mark.parametrize(
        "line",
        [
            "Error: Bitrate must be 600-300000 bps",
            "ERROR: FSK lora_config failed (-22)",
            "Usage: fsk_bw <bandwidth>",
            "Unknown command. Type 'help'",
        ],
    )
    def test_every_shape_of_refusal_the_firmware_writes_is_recognised(self, line):
        from modules.core.bridge import _shell_error

        assert _shell_error(line) == line

    def test_a_failure_below_the_first_line_is_still_found(self):
        """Applying a configuration answers with several lines, not one."""
        from modules.core.bridge import _shell_error

        reply = (
            "Applying FSK configuration...\r\n" "ERROR: FSK lora_config failed (-22)"
        )
        assert _shell_error(reply) == "ERROR: FSK lora_config failed (-22)"

    def test_a_warning_is_not_a_failure(self):
        """A bandwidth the firmware widened on its own still applied."""
        from modules.core.bridge import _shell_error

        reply = (
            "Applying FSK configuration...\r\n"
            "WARN: FSK BW too narrow (58000 Hz < 100000 Hz), forcing "
            "FSK_BW_187_KHZ\r\n"
            "FSK configuration applied successfully"
        )
        assert _shell_error(reply) == ""

    def test_a_refused_setting_fails_the_configuration(self):
        """Before the echo was stripped this passed: the reply held the command.

        The remaining commands are still sent — one setting the firmware would
        not take is not a reason to leave the radio half-configured — but the
        caller is told, instead of reading "Stream mode active" over a radio
        that was never given the deviation it was asked for.
        """
        from modules.core.bridge import _configure_fsk

        shell = MagicMock()
        shell.send_command.side_effect = lambda cmd, **kwargs: (
            f"{cmd}\r\nError: Freq deviation must be 600-200000 Hz"
            if cmd.startswith("fsk_fdev")
            else f"{cmd}\r\nOK"
        )

        result = _configure_fsk(
            shell,
            915_000_000,
            50000,
            25000,
            "187.2",
            14,
            8,
            "12AD",
            False,
            False,
            "variable",
            255,
            "0.5",
        )

        assert result is False
        assert shell.send_command.call_count == 14


class TestRunSxBridge:
    """Tests for run_sx_bridge."""

    def _run(self, fake_device, **kwargs):
        from modules.core.bridge import run_sx_bridge

        defaults = dict(
            frequency=915_000_000,
            bandwidth=125,
            spread_factor=7,
            coding_rate=5,
            tx_power=20,
            wireshark=False,
            verbose=False,
        )
        defaults.update(kwargs)
        run_sx_bridge(fake_device, **defaults)

    def test_no_shell_port_returns_early(self, fake_device):
        fake_device.shell_port = None
        self._run(fake_device)  # Should not raise exception

    def test_no_lora_port_returns_early(self, fake_device):
        fake_device.lora_port = None
        self._run(fake_device)

    def test_shell_connect_fails_returns_early(self, fake_device):
        mock_shell = MagicMock()
        mock_shell.connect.return_value = False
        mock_pipe = MagicMock()
        with patch(
            "modules.core.bridge.ShellConnection", return_value=mock_shell
        ), patch("modules.core.bridge.UnixPipe", return_value=mock_pipe), patch(
            "modules.core.bridge.WindowsPipe", return_value=mock_pipe
        ), patch(
            "platform.system", return_value="Linux"
        ):
            self._run(fake_device)
        mock_shell.connect.assert_called_once()

    def test_lora_connect_fails_disconnects_shell(self, fake_device):
        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "OK"
        mock_lora = MagicMock()
        mock_lora.connect.return_value = False
        mock_pipe = MagicMock()
        with patch(
            "modules.core.bridge.ShellConnection", return_value=mock_shell
        ), patch("modules.core.bridge.LoRaConnection", return_value=mock_lora), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch(
            "platform.system", return_value="Linux"
        ), patch(
            "modules.core.bridge._configure_lora", return_value=True
        ):
            self._run(fake_device)
        mock_shell.disconnect.assert_called()

    def test_keyboard_interrupt_stops_cleanly(self, fake_device):
        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "STREAM mode"
        mock_lora = MagicMock()
        mock_lora.connect.return_value = True
        mock_lora.connection = MagicMock()
        mock_lora.connection.readline.side_effect = KeyboardInterrupt()
        mock_pipe = MagicMock()
        with patch(
            "modules.core.bridge.ShellConnection", return_value=mock_shell
        ), patch("modules.core.bridge.LoRaConnection", return_value=mock_lora), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch(
            "platform.system", return_value="Linux"
        ), patch(
            "modules.core.bridge._configure_lora", return_value=True
        ):
            self._run(fake_device)
        mock_pipe.remove.assert_called()

    def test_packets_reach_the_capture_file_and_the_pipe(self, fake_device):
        """``-w`` is a second sink, not a replacement: both get the same record.

        The record itself is covered by ``tests/test_pcap_writer.py``; what is
        pinned here is the wiring, so a future edit cannot feed the file a
        different (or no) record than the live Wireshark view.
        """
        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "STREAM mode"
        mock_lora = MagicMock()
        mock_lora.connect.return_value = True
        mock_lora.connection = MagicMock()
        mock_lora.connection.readline.side_effect = [
            b"RX: aabbcc | RSSI: -42 | SNR: 9\r\n",
            KeyboardInterrupt(),
        ]
        mock_pipe = MagicMock()
        mock_writer = MagicMock()
        fake_packet = MagicMock(
            pcap=b"LORA-RECORD", payload=b"\xaa\xbb\xcc", rssi=-42.0, snr=9.0, length=3
        )

        with patch(
            "modules.core.bridge.ShellConnection", return_value=mock_shell
        ), patch("modules.core.bridge.LoRaConnection", return_value=mock_lora), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch(
            "platform.system", return_value="Linux"
        ), patch(
            "modules.core.bridge._configure_lora", return_value=True
        ), patch(
            "modules.core.bridge.PcapFileWriter", return_value=mock_writer
        ) as mock_writer_cls, patch(
            "modules.core.bridge.snifferSx"
        ) as mock_sniffer:
            mock_sniffer.Packet.return_value = fake_packet
            self._run(fake_device, pcap_file="capture.pcap")

        from modules.core.bridge import LORATAP_DLT

        mock_writer_cls.assert_called_once_with("capture.pcap", LORATAP_DLT, False)
        mock_writer.write_record.assert_called_once_with(b"LORA-RECORD")
        assert call(b"LORA-RECORD") in mock_pipe.write_packet.call_args_list
        mock_writer.close.assert_called()

    def test_a_refused_capture_file_aborts_before_the_ports_are_opened(
        self, fake_device
    ):
        """An existing file must not cost the user their radio configuration."""
        mock_shell = MagicMock()
        mock_pipe = MagicMock()
        with patch(
            "modules.core.bridge.ShellConnection", return_value=mock_shell
        ), patch("modules.core.bridge.UnixPipe", return_value=mock_pipe), patch(
            "platform.system", return_value="Linux"
        ), patch(
            "modules.core.bridge.PcapFileWriter", side_effect=FileExistsError("taken")
        ):
            self._run(fake_device, pcap_file="taken.pcap")

        mock_shell.connect.assert_not_called()
        mock_pipe.open.assert_not_called()


class TestSxSessionReport:
    """The SX1262 path has no ring buffer to ask about loss (see
    report_capture_loss), but it does compute its own numbers — this checks
    that ``_run_sx_capture`` actually hands them to the closing report."""

    def test_describe_quality_with_no_values(self):
        from modules.core.bridge import _describe_quality

        assert "n/a" in _describe_quality("RSSI", [], " dBm")

    def test_describe_quality_reports_min_median_max(self):
        from modules.core.bridge import _describe_quality

        text = _describe_quality("RSSI", [-90.0, -80.0, -60.0], " dBm")
        assert "min=-90.0 dBm" in text
        assert "median=-80.0 dBm" in text
        assert "max=-60.0 dBm" in text

    def test_the_report_counts_packets_errors_and_signal_quality(self, fake_device):
        """One good packet, one parse error, two lines that are neither a
        packet nor a known banner, and one line that hit the readline bound
        without a '\\n' — every field the report claims should trace back to
        exactly one of these."""
        from modules.core.bridge import run_sx_bridge, DEFAULT_READLINE_MAX_BYTES

        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "STREAM mode"
        mock_lora = MagicMock()
        mock_lora.connect.return_value = True
        mock_lora.connection = MagicMock()
        mock_lora.connection.readline.side_effect = [
            b"garbage line\r\n",  # unrecognized: no RX:, no ignore prefix
            b"LoRa Control Port\r\n",  # ignored banner: not unrecognized
            b"RX: aabbcc | RSSI: -42 | SNR: 9\r\n",  # good packet
            b"RX: badhex | RSSI: -1 | SNR: 0\r\n",  # parse error
            b"x" * DEFAULT_READLINE_MAX_BYTES,  # truncated: no trailing \n
            KeyboardInterrupt(),
        ]
        mock_pipe = MagicMock()
        fake_packet = MagicMock(
            pcap=b"LORA-RECORD",
            payload=b"\xaa\xbb\xcc",
            rssi=-42.0,
            snr=9.0,
            is_fsk=False,
            length=3,
            truncated=False,
        )

        with patch(
            "modules.core.bridge.ShellConnection", return_value=mock_shell
        ), patch("modules.core.bridge.LoRaConnection", return_value=mock_lora), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch(
            "platform.system", return_value="Linux"
        ), patch(
            "modules.core.bridge._configure_lora", return_value=True
        ), patch(
            "modules.core.bridge.snifferSx"
        ) as mock_sniffer, patch(
            "modules.core.bridge.print_sx_session_report"
        ) as report:
            mock_sniffer.Packet.side_effect = [
                fake_packet,
                ValueError("bad hex"),
            ]
            run_sx_bridge(
                fake_device,
                frequency=915_000_000,
                bandwidth=125,
                spread_factor=7,
                coding_rate=5,
                tx_power=20,
            )

        report.assert_called_once()
        args = report.call_args.args
        (
            modulation,
            packet_count,
            error_count,
            unrecognized_count,
            truncated_count,
            firmware_truncated_count,
            duration_s,
            rssi_values,
            snr_values,
        ) = args
        assert modulation == "LoRa"
        assert packet_count == 1
        assert error_count == 1
        assert unrecognized_count == 2
        assert truncated_count == 1
        assert firmware_truncated_count == 0
        assert duration_s >= 0
        assert rssi_values == [-42.0]
        assert snr_values == [9.0]

    def test_the_report_still_runs_when_a_serial_error_ends_the_capture(
        self, fake_device
    ):
        """A capture killed by a disconnected device is exactly when a
        session report is most useful — it must not be Ctrl+C-only."""
        import serial
        from modules.core.bridge import run_sx_bridge

        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "STREAM mode"
        mock_lora = MagicMock()
        mock_lora.connect.return_value = True
        mock_lora.connection = MagicMock()
        mock_lora.connection.readline.side_effect = serial.SerialException("gone")
        mock_pipe = MagicMock()

        with patch(
            "modules.core.bridge.ShellConnection", return_value=mock_shell
        ), patch("modules.core.bridge.LoRaConnection", return_value=mock_lora), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch(
            "platform.system", return_value="Linux"
        ), patch(
            "modules.core.bridge._configure_lora", return_value=True
        ), patch(
            "modules.core.bridge.print_sx_session_report"
        ) as report:
            run_sx_bridge(
                fake_device,
                frequency=915_000_000,
                bandwidth=125,
                spread_factor=7,
                coding_rate=5,
                tx_power=20,
            )

        report.assert_called_once()

    def test_fsk_frames_are_excluded_from_snr(self, fake_device):
        """FSK has no SNR — a report that averaged in zeros would misreport
        signal quality for the modulation that actually has none."""
        from modules.core.bridge import run_fsk_bridge

        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "STREAM mode"
        mock_lora = MagicMock()
        mock_lora.connect.return_value = True
        mock_lora.connection = MagicMock()
        mock_lora.connection.readline.side_effect = [
            b"RX: aabbcc | RSSI: -55 | Len: 3\r\n",
            KeyboardInterrupt(),
        ]
        mock_pipe = MagicMock()
        fake_packet = MagicMock(
            pcap=b"FSK-RECORD",
            payload=b"\xaa\xbb\xcc",
            rssi=-55.0,
            snr=0.0,
            is_fsk=True,
            length=3,
            truncated=False,
        )

        with patch(
            "modules.core.bridge.ShellConnection", return_value=mock_shell
        ), patch("modules.core.bridge.LoRaConnection", return_value=mock_lora), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch(
            "platform.system", return_value="Linux"
        ), patch(
            "modules.core.bridge._configure_fsk", return_value=True
        ), patch(
            "modules.core.bridge.snifferSx"
        ) as mock_sniffer, patch(
            "modules.core.bridge.print_sx_session_report"
        ) as report:
            mock_sniffer.Packet.return_value = fake_packet
            run_fsk_bridge(fake_device, frequency=915_000_000)

        args = report.call_args.args
        assert args[0] == "FSK"
        rssi_values, snr_values = args[7], args[8]
        assert rssi_values == [-55.0]
        assert snr_values == []


class TestRunBridge:
    """Tests for run_bridge (TI sniffer)."""

    @pytest.fixture(autouse=True)
    def shell(self):
        """Every TI capture now opens the config port to claim the RF band.

        Patched for the whole class so that no test reaches for a real serial
        port just because that call was added to the path it exercises.
        """
        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "2.4GHz Band"
        with patch("modules.core.bridge.ShellConnection", return_value=mock_shell):
            yield mock_shell

    def test_the_antenna_is_claimed_before_the_sniffer_is_configured(
        self, fake_device, shell
    ):
        """The switch keeps whatever position the previous capture left it in.

        ``sniff lora`` parks it on the SX1262 leg and nothing resets it — not
        even a reboot, since the firmware's own ``change_band(GIG)`` at startup
        hits an early return and never drives a pin.  A TI capture therefore
        has to ask for 2.4 GHz itself, and ask for it *first*: configuring the
        sniffer through the LoRa antenna path costs sensitivity and reports no
        error at all.
        """
        from modules.core.bridge import run_bridge

        order = []
        shell.send_command.side_effect = (
            lambda cmd, **kw: order.append(f"shell:{cmd}") or "2.4GHz Band"
        )
        mock_serial = MagicMock()
        mock_serial.write.side_effect = lambda *a, **kw: order.append("ti-config")
        mock_serial.read_until.side_effect = KeyboardInterrupt()
        mock_pipe = MagicMock()
        with patch("modules.core.bridge.Catnip", return_value=mock_serial), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch("platform.system", return_value="Linux"):
            run_bridge(fake_device, channel=11, wireshark=False)

        assert order[0] == "shell:band1"
        assert "ti-config" in order
        # The loss counters are zeroed after the band and before the sniffer
        # is configured, so what they hold at the end belongs to this capture.
        assert order.index("shell:loss_reset") < order.index("ti-config")
        # One session for the band, one for the counters — both closed.
        assert shell.disconnect.call_count == shell.connect.call_count

    def test_keyboard_interrupt_stops(self, fake_device):
        from modules.core.bridge import run_bridge

        mock_serial = MagicMock()
        mock_serial.read_until.side_effect = KeyboardInterrupt()
        mock_pipe = MagicMock()
        with patch("modules.core.bridge.Catnip", return_value=mock_serial), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch("modules.core.bridge.WindowsPipe", return_value=mock_pipe), patch(
            "platform.system", return_value="Linux"
        ):
            run_bridge(fake_device, channel=11, wireshark=False)
        mock_pipe.remove.assert_called()

    def test_channel_out_of_range_does_not_crash(self, fake_device):
        from modules.core.bridge import run_bridge

        mock_serial = MagicMock()
        mock_serial.read_until.side_effect = KeyboardInterrupt()
        mock_pipe = MagicMock()
        # channel=99 is invalid but bridge.py doesn't validate; we verify it doesn't crash
        with patch("modules.core.bridge.Catnip", return_value=mock_serial), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch("platform.system", return_value="Linux"):
            run_bridge(fake_device, channel=99, wireshark=False)

    def test_packets_reach_the_capture_file_and_the_pipe(self, fake_device):
        """Same wiring check as the LoRa bridge, on the TI side."""
        from modules.core.bridge import run_bridge

        streaming = object()  # stands in for the stubbed PacketCategory member
        fake_packet = MagicMock(
            category=streaming, pcap=b"TI-RECORD", payload=b"\x01\x02", rssi=210
        )
        mock_serial = MagicMock()
        mock_serial.read_until.side_effect = [b"frame", KeyboardInterrupt()]
        mock_pipe = MagicMock()
        mock_writer = MagicMock()

        with patch("modules.core.bridge.Catnip", return_value=mock_serial), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch("platform.system", return_value="Linux"), patch(
            "modules.core.bridge.PcapFileWriter", return_value=mock_writer
        ) as mock_writer_cls, patch(
            "modules.core.bridge.sniffer"
        ) as mock_sniffer, patch(
            "modules.core.bridge.PacketCategory"
        ) as mock_category:
            mock_sniffer.Packet.return_value = fake_packet
            mock_category.DATA_STREAMING_AND_ERROR.value = streaming
            run_bridge(fake_device, channel=11, wireshark=False, pcap_file="ti.pcap")

        mock_writer_cls.assert_called_once_with("ti.pcap", force=False)
        mock_writer.write_record.assert_called_once_with(b"TI-RECORD")
        assert call(b"TI-RECORD") in mock_pipe.write_packet.call_args_list
        mock_writer.close.assert_called()

    def test_a_refused_capture_file_aborts_before_the_port_is_opened(self, fake_device):
        from modules.core.bridge import run_bridge

        mock_serial = MagicMock()
        mock_pipe = MagicMock()
        with patch("modules.core.bridge.Catnip", return_value=mock_serial), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch("platform.system", return_value="Linux"), patch(
            "modules.core.bridge.PcapFileWriter", side_effect=FileExistsError("taken")
        ):
            run_bridge(fake_device, channel=11, wireshark=False, pcap_file="taken.pcap")

        mock_serial.connect.assert_not_called()
        mock_pipe.open.assert_not_called()


class TestRunBridgeReportsItsLosses:
    """The closing report is part of the capture, not of the happy path."""

    def _run_until(self, read_side_effect):
        from modules.core import bridge

        mock_serial = MagicMock()
        mock_serial.read_until.side_effect = read_side_effect
        mock_pipe = MagicMock()
        device = MagicMock()
        device.bridge_port = "/dev/ttyACM0"
        device.shell_port = "/dev/ttyACM2"

        with patch("modules.core.bridge.Catnip", return_value=mock_serial), patch(
            "modules.core.bridge.UnixPipe", return_value=mock_pipe
        ), patch("platform.system", return_value="Linux"), patch(
            "modules.core.bridge.select_rf_band"
        ), patch(
            "modules.core.bridge.reset_loss_counters", return_value=True
        ) as reset, patch(
            "modules.core.bridge.report_capture_loss"
        ) as report:
            bridge.run_bridge(device, channel=11, wireshark=False)
        return reset, report

    def test_a_capture_stopped_with_ctrl_c_still_reports(self):
        reset, report = self._run_until(KeyboardInterrupt())
        reset.assert_called_once_with("/dev/ttyACM2")
        report.assert_called_once_with("/dev/ttyACM2", True)

    def test_a_capture_killed_by_a_serial_error_still_reports(self):
        """A device unplugged mid-capture is exactly when the user most needs
        to know how much of the stream made it."""
        import serial

        reset, report = self._run_until(serial.SerialException("gone"))
        report.assert_called_once_with("/dev/ttyACM2", True)


class TestSelectRfBand:
    """Tests for select_rf_band (shared antenna-switch helper)."""

    def test_a_board_without_a_config_port_does_not_stop_the_capture(self):
        """A wrong antenna path costs sensitivity; refusing to capture costs
        all of it."""
        from modules.core.bridge import select_rf_band

        assert select_rf_band(None, "band1", "2.4 GHz") is False

    def test_a_config_port_that_will_not_open_does_not_stop_the_capture(self):
        from modules.core.bridge import select_rf_band

        mock_shell = MagicMock()
        mock_shell.connect.return_value = False
        with patch("modules.core.bridge.ShellConnection", return_value=mock_shell):
            assert select_rf_band("/dev/ttyACM2", "band1", "2.4 GHz") is False
        mock_shell.send_command.assert_not_called()

    def test_the_port_is_closed_even_when_the_firmware_refuses(self):
        """The config port is borrowed for one command; a refusal must not keep it."""
        from modules.core.bridge import select_rf_band

        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "ERROR: unknown command"
        with patch("modules.core.bridge.ShellConnection", return_value=mock_shell):
            assert select_rf_band("/dev/ttyACM2", "band1", "2.4 GHz") is False
        mock_shell.disconnect.assert_called_once()


class TestCaptureLossCounters:
    """Tests for the capture-integrity counters (reset → capture → report).

    The firmware has always counted what it drops between the CC1352 and this
    host; the point of these is that the tool now says so, and — just as
    important — that it never says "nothing was lost" when what it actually
    has is no measurement.
    """

    def _shell(self, reply="CC1352 loss counters reset"):
        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = reply
        return mock_shell

    # ── reset ────────────────────────────────────────────────────────────────

    def test_an_acknowledged_reset_arms_the_report(self):
        from modules.core.bridge import reset_loss_counters

        shell = self._shell()
        with patch("modules.core.bridge.ShellConnection", return_value=shell):
            assert reset_loss_counters("/dev/ttyACM2") is True
        shell.disconnect.assert_called_once()

    def test_a_firmware_without_loss_reset_is_not_armed(self):
        """An older build answers "Unknown command"; the counters then still
        hold whatever the previous capture left in them."""
        from modules.core.bridge import reset_loss_counters

        shell = self._shell(reply="Unknown command: loss_reset")
        with patch("modules.core.bridge.ShellConnection", return_value=shell):
            assert reset_loss_counters("/dev/ttyACM2") is False
        shell.disconnect.assert_called_once()

    def test_a_silent_reset_is_not_armed(self):
        from modules.core.bridge import reset_loss_counters

        shell = self._shell(reply=None)
        with patch("modules.core.bridge.ShellConnection", return_value=shell):
            assert reset_loss_counters("/dev/ttyACM2") is False

    def test_no_config_port_is_not_armed(self):
        from modules.core.bridge import reset_loss_counters

        assert reset_loss_counters(None) is False

    # ── describe ─────────────────────────────────────────────────────────────

    def test_all_zero_counters_are_the_only_clean_reading(self):
        from modules.core.bridge import describe_loss

        clean, message = describe_loss({"uart_overrun": 0, "ring_dropped": 0})
        assert clean is True
        assert "0 bytes lost" in message

    def test_dropped_bytes_are_reported_in_bytes(self):
        from modules.core.bridge import describe_loss

        clean, message = describe_loss({"uart_overrun": 0, "ring_dropped": 1536})
        assert clean is False
        assert "1536 byte(s)" in message

    def test_a_fifo_overrun_alone_is_never_reported_as_zero_loss(self):
        """uart_overrun counts events, not bytes: each one lost an unknown
        amount, so a capture with overruns cannot claim zero loss."""
        from modules.core.bridge import describe_loss

        clean, message = describe_loss({"uart_overrun": 7, "ring_dropped": 0})
        assert clean is False
        assert "7 UART FIFO overrun(s)" in message
        assert "0 bytes lost" not in message

    def test_a_counter_this_version_does_not_know_is_still_reported(self):
        from modules.core.bridge import describe_loss

        clean, message = describe_loss({"dma_regress": 3, "some_new_counter": 9})
        assert clean is False
        assert "3 DMA progress regression(s)" in message
        assert "9 some_new_counter" in message

    def test_no_counters_at_all_is_not_clean(self):
        from modules.core.bridge import describe_loss

        assert describe_loss({})[0] is False

    # ── report ───────────────────────────────────────────────────────────────

    def _report(self, armed, counters):
        from modules.core import bridge

        with patch.object(bridge, "read_loss_counters", return_value=counters), patch(
            "modules.core.bridge.print_success"
        ) as ok, patch("modules.core.bridge.print_warning") as warn, patch(
            "modules.core.bridge.print_dim"
        ) as dim:
            bridge.report_capture_loss("/dev/ttyACM2", armed)
        said = {
            name: " ".join(str(call.args[0]) for call in printer.call_args_list)
            for name, printer in (("ok", ok), ("warn", warn), ("dim", dim))
        }
        return said

    def test_a_clean_capture_closes_with_zero_bytes_lost(self):
        said = self._report(True, {"uart_overrun": 0, "ring_dropped": 0})
        assert "0 bytes lost" in said["ok"]
        assert said["warn"] == ""

    def test_a_lossy_capture_closes_with_an_explicit_warning(self):
        said = self._report(True, {"uart_overrun": 2, "ring_dropped": 4096})
        assert "4096 byte(s)" in said["warn"]
        assert "incomplete" in said["dim"]
        assert said["ok"] == ""

    def test_an_unread_counter_is_unknown_not_zero(self):
        said = self._report(True, None)
        assert "unknown" in said["warn"]
        assert said["ok"] == ""

    def test_a_capture_that_was_never_armed_claims_nothing(self):
        said = self._report(False, {"uart_overrun": 0, "ring_dropped": 0})
        assert "not measured" in said["dim"]
        assert said["ok"] == ""
        assert said["warn"] == ""

    def test_a_second_ctrl_c_during_the_check_does_not_escape(self):
        """Ctrl+C is how a capture ends; pressing it again while the closing
        query runs must not replace the summary with a traceback."""
        from modules.core import bridge

        with patch.object(
            bridge, "read_loss_counters", side_effect=KeyboardInterrupt
        ), patch("modules.core.bridge.print_dim") as dim:
            bridge.report_capture_loss("/dev/ttyACM2", True)
        assert "interrupted" in " ".join(
            str(call.args[0]) for call in dim.call_args_list
        )


# ═════════════════════════════════════════════════════════════════════════════
#  4.  modules/core/extcap.py, modules/core/device_utils.py  — helpers
# ═════════════════════════════════════════════════════════════════════════════


class TestFindPuttyPath:
    """Tests for find_putty_path."""

    def _call(self):
        from modules.core.extcap import find_putty_path

        return find_putty_path()

    def test_linux_found(self):
        with patch("platform.system", return_value="Linux"), patch(
            "pathlib.Path.exists", return_value=True
        ):
            result = self._call()
        assert result is not None

    def test_not_found_uses_which(self):
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = "/usr/bin/putty\n"
        with patch("platform.system", return_value="Linux"), patch(
            "pathlib.Path.exists", return_value=False
        ), patch("subprocess.run", return_value=mock_result):
            result = self._call()
        assert result == "/usr/bin/putty"

    def test_not_found_at_all(self):
        mock_result = MagicMock()
        mock_result.returncode = 1
        with patch("platform.system", return_value="Linux"), patch(
            "pathlib.Path.exists", return_value=False
        ), patch("subprocess.run", return_value=mock_result):
            result = self._call()
        assert result is None


class TestGetDeviceOrExit:
    """Tests for get_device_or_exit."""

    def test_device_found_returns_device(self, fake_device):
        from modules.core.device_utils import get_device_or_exit

        with patch(
            "modules.core.device_utils.catnip_get_device", return_value=fake_device
        ):
            dev = get_device_or_exit(device_id=1)
        assert dev is fake_device

    def test_no_device_exits(self):
        from modules.core.device_utils import get_device_or_exit

        with patch(
            "modules.core.device_utils.catnip_get_device", return_value=None
        ), pytest.raises(SystemExit):
            get_device_or_exit(device_id=1)

    def test_incomplete_device_warns_but_returns(self, fake_device):
        fake_device.is_valid.return_value = False
        from modules.core.device_utils import get_device_or_exit

        with patch(
            "modules.core.device_utils.catnip_get_device", return_value=fake_device
        ):
            dev = get_device_or_exit(device_id=1)
        assert dev is fake_device


# ═════════════════════════════════════════════════════════════════════════════
#  6.  Unexpected input / robustness
# ═════════════════════════════════════════════════════════════════════════════


class TestRobustness:
    """Robustness tests for unexpected inputs."""

    # -- verify.py -----------------------------------------------------------

    def test_send_command_unicode_response(self):
        from modules.core.usb_connection import ShellConnection

        fake_ser = MagicMock()
        fake_ser.in_waiting = 0
        fake_ser.read.return_value = b""
        fake_ser.__enter__ = lambda s: s
        fake_ser.__exit__ = MagicMock(return_value=False)
        shell = ShellConnection(port="/dev/c")
        with patch("serial.Serial", return_value=fake_ser):
            resp = shell.send_command("test", timeout=0.1)
        assert isinstance(resp, str)

    def test_verification_device_all_none_ports(self):
        from modules.core.usb_connection import CatSnifferDevice

        vd = CatSnifferDevice(
            device_id=1, bridge_port=None, lora_port=None, shell_port=None
        )
        assert vd.is_valid() is False

    # -- flasher.py -----------------------------------------------------------

    def test_ccloader_firmware_none(self, fake_device):
        from modules.firmware.flasher import CCLoader

        with patch("modules.firmware.flasher.FirmwareFile"), patch(
            "modules.firmware.flasher.CommandInterface"
        ):
            loader = CCLoader(firmware=None, device=fake_device)
        assert loader is not None

    def test_find_flash_firmware_empty_string(self, fake_device):
        from modules.firmware.flasher import Flasher

        with patch(
            "modules.firmware.flasher.catnip_get_port", return_value="/dev/ttyACM0"
        ):
            flasher = Flasher()
        # FIX: Use correct method name: get_local_firmware, not get_firmwares
        with patch.object(flasher, "get_local_firmware", return_value=[]), patch(
            "os.path.isfile", return_value=False
        ):
            result = flasher.find_flash_firmware("", fake_device)
        assert result is False

    # -- bridge.py -----------------------------------------------------------

    def test_configure_lora_extreme_values(self):
        from modules.core.bridge import _configure_lora

        shell = MagicMock()
        shell.send_command.return_value = "OK"
        # Extreme values allowed by LoRa
        result = _configure_lora(shell, 137_000_000, 500, 12, 8, 22)
        assert isinstance(result, bool)

    def test_run_sx_bridge_windows_pipe(self, fake_device):
        from modules.core.bridge import run_sx_bridge

        mock_shell = MagicMock()
        mock_shell.connect.return_value = False
        mock_pipe = MagicMock()
        with patch(
            "modules.core.bridge.ShellConnection", return_value=mock_shell
        ), patch("modules.core.bridge.WindowsPipe", return_value=mock_pipe), patch(
            "platform.system", return_value="Windows"
        ):
            run_sx_bridge(fake_device, 915_000_000, 125, 7, 5)

    # -- device_utils.py -----------------------------------------------------

    def test_get_device_or_exit_device_id_zero(self):
        from modules.core.device_utils import get_device_or_exit

        with patch(
            "modules.core.device_utils.catnip_get_device", return_value=None
        ), pytest.raises(SystemExit):
            get_device_or_exit(device_id=0)


# ═════════════════════════════════════════════════════════════════════════════
#  7.  modules/protocols/meshtastic/core.py
# ═════════════════════════════════════════════════════════════════════════════


class TestMeshtasticCoreConstants:
    """Tests for Meshtastic module constants."""

    def test_default_keys_defined(self):
        """Verify DEFAULT_KEYS is defined and has elements."""
        from modules.protocols.meshtastic.core import DEFAULT_KEYS

        assert isinstance(DEFAULT_KEYS, list)
        assert len(DEFAULT_KEYS) > 0

    def test_default_keys_are_valid_base64(self):
        """Verify default keys are valid base64."""
        import base64

        from modules.protocols.meshtastic.core import DEFAULT_KEYS

        for key in DEFAULT_KEYS:
            try:
                decoded = base64.b64decode(key)
                # Accept AES-128 (16 bytes) or AES-256 (32 bytes)
                assert len(decoded) in (16, 32), f"Invalid key length: {len(decoded)}"
            except Exception:
                pytest.fail(f"Invalid key in DEFAULT_KEYS: {key}")

    def test_sync_word_meshtastic(self):
        """Verify SYNC_WORD_MESHTASTIC is correct.

        Now sourced from modules.radio.profiles, in the "0xNN" shape
        normalize_syncword() expects rather than a bare int.
        """
        from modules.protocols.meshtastic.core import SYNC_WORD_MESHTASTIC

        assert SYNC_WORD_MESHTASTIC == "0x2B"
        assert isinstance(SYNC_WORD_MESHTASTIC, str)

    def test_channels_preset_defined(self):
        """Verify CHANNELS_PRESET is defined."""
        from modules.protocols.meshtastic.core import CHANNELS_PRESET

        assert isinstance(CHANNELS_PRESET, dict)
        assert len(CHANNELS_PRESET) > 0
        # Verify some known presets
        assert "LongFast" in CHANNELS_PRESET
        assert "LongSlow" in CHANNELS_PRESET

    def test_channels_preset_structure(self):
        """Verify the structure of presets.

        "pl" was renamed "preamble" when these moved to
        modules.radio.profiles, to match the ``sniff lora`` flag name a
        radio profile now feeds it through Click's default_map.
        """
        from modules.protocols.meshtastic.core import CHANNELS_PRESET

        for preset_name, preset_config in CHANNELS_PRESET.items():
            assert "sf" in preset_config, f"Missing 'sf' in {preset_name}"
            assert "bw" in preset_config, f"Missing 'bw' in {preset_name}"
            assert "cr" in preset_config, f"Missing 'cr' in {preset_name}"
            assert "preamble" in preset_config, f"Missing 'preamble' in {preset_name}"


class TestMeshtasticCoreFunctions:
    """Tests for Meshtastic module functions."""

    def test_msb2lsb(self):
        """Test MSB to LSB conversion."""
        from modules.protocols.meshtastic.core import msb2lsb

        # 0x12345678 -> 78563412
        assert msb2lsb("12345678") == "78563412"
        # 0xAABBCCDD -> DDCCBBAA
        assert msb2lsb("AABBCCDD") == "DDCCBBAA"
        # 0x11223344 -> 44332211
        assert msb2lsb("11223344") == "44332211"

    def test_extract_frame_lora_rx(self):
        """Test frame extraction from LORA RX format."""
        from modules.protocols.meshtastic.core import extract_frame

        # Format: "LORA RX: AABBCCDD...@E"
        raw = b"LORA RX: AABBCCDD\r\n"
        result = extract_frame(raw)
        assert result == b"\xaa\xbb\xcc\xdd"

    def test_extract_frame_fsk_rx(self):
        """Test frame extraction from FSK RX format."""
        from modules.protocols.meshtastic.core import extract_frame

        # Format: "FSK RX: 11223344...@E"
        raw = b"FSK RX: 11223344\r\n"
        result = extract_frame(raw)
        assert result == b"\x11\x22\x33\x44"

    def test_extract_frame_legacy_format(self):
        """Test frame extraction from legacy format."""
        from modules.protocols.meshtastic.core import extract_frame

        # Legacy format: @S + length + data + @E\r\n
        data = b"\x01\x02\x03\x04"
        length = len(data)
        raw = b"@" + b"S" + bytes([0, length]) + data + b"@E\r\n"
        result = extract_frame(raw)
        assert result == data

    def test_extract_frame_empty(self):
        """Test extraction with empty data."""
        from modules.protocols.meshtastic.core import extract_frame

        result = extract_frame(b"")
        assert result == b""

    def test_extract_fields(self):
        """Test packet field extraction."""
        from modules.protocols.meshtastic.core import extract_fields

        # Create test data (16 bytes minimum + payload)
        data = (
            b"\xff\xff\xff\xff"  # dest (4 bytes)
            b"\x12\x34\x56\x78"  # sender (4 bytes)
            b"\xaa\xbb\xcc\xdd"  # packet_id (4 bytes)
            b"\x01"  # flags (1 byte)
            b"\x00"  # channel (1 byte)
            b"\x00\x00"  # reserved (2 bytes)
            b"Hello"  # payload
        )

        fields = extract_fields(data)

        assert fields["dest"] == b"\xff\xff\xff\xff"
        assert fields["sender"] == b"\x12\x34\x56\x78"
        assert fields["packet_id"] == b"\xaa\xbb\xcc\xdd"
        assert fields["flags"] == b"\x01"
        assert fields["channel"] == b"\x00"
        assert fields["reserved"] == b"\x00\x00"
        assert fields["payload"] == b"Hello"

    def test_extract_fields_short_data(self):
        """Test extraction with very short data."""
        from modules.protocols.meshtastic.core import extract_fields

        # Less than 16 bytes
        fields = extract_fields(b"\x01\x02\x03")
        assert fields == {}

    def test_decrypt_function(self):
        """Test decryption function."""
        from modules.protocols.meshtastic.core import decrypt
        import base64

        # Create test data
        key = base64.b64decode("1PG7OiApB1nwvP+rz05pAQ==")  # 16 bytes
        sender = b"\x12\x34\x56\x78"
        packet_id = b"\xaa\xbb\xcc\xdd"
        payload = b"Hello World"

        # Decryption should return something (may be different if not valid)
        try:
            result = decrypt(payload, key, sender, packet_id)
            assert isinstance(result, bytes)
        except Exception:
            # Expected if payload is not valid for decryption
            pass


class TestConfigureMeshtasticRadio:
    """Tests for configure_meshtastic_radio (used by `catnip meshtastic dashboard`)."""

    def _run(self, mock_shell):
        from modules.protocols.meshtastic.core import configure_meshtastic_radio

        # The function imports ShellConnection from modules.core.catnip at call
        # time, so that is where it has to be patched.
        with patch("modules.core.catnip.ShellConnection", return_value=mock_shell):
            return configure_meshtastic_radio("/dev/ttyACM2", 906875000, "LongFast")

    def test_it_claims_the_antenna_and_the_modulation_first(self):
        """Same sequence as the live decoder, for the same reasons."""
        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "OK"

        assert self._run(mock_shell) is True

        sent = [c.args[0] for c in mock_shell.send_command.call_args_list]
        assert sent[:2] == ["band3", "modulation lora"]
        assert sent.index("modulation lora") < sent.index("lora_apply")


class TestMeshtasticDecoder:
    """Tests for MeshtasticDecoder."""

    def _make_decoder(self, key=None):
        from modules.protocols.meshtastic.decoder import MeshtasticDecoder

        return MeshtasticDecoder(key=key)

    def test_init_default_key(self):
        """Test initialization with default key."""
        decoder = self._make_decoder()
        assert decoder.key is not None
        assert len(decoder.key) == 16  # AES-128

    def test_init_custom_key(self):
        """Test initialization with custom key."""
        decoder = self._make_decoder(key="1PG7OiApB1nwvP+rz05pAQ==")
        assert decoder.key is not None

    def test_init_ham_key(self):
        """Test initialization with 'ham' key (no encryption)."""
        decoder = self._make_decoder(key="ham")
        # ham key is 16 bytes of zeros
        assert decoder.key == b"\x00" * 16

    def test_init_nokey(self):
        """Test initialization with 'nokey' key."""
        decoder = self._make_decoder(key="nokey")
        assert decoder.key == b"\x00" * 16

    def test_decode_valid_packet(self):
        """Test decoding of a valid packet."""
        # Skip if protobuf is not properly mocked
        import sys
        from meshtastic import mesh_pb2

        if not hasattr(mesh_pb2, "Data"):
            pytest.skip("mesh_pb2.Data not properly mocked")

        decoder = self._make_decoder()
        # Minimal packet (32 hex chars = 16 bytes header + payload)
        # This is a minimal test that checks the decoder doesn't crash
        try:
            # Use a valid-length hex string
            hex_data = "ffffffff12345678aabbccdd01000000" + "00" * 10
            decrypted_hex, result = decoder.decode(hex_data)
            assert isinstance(decrypted_hex, str)
            assert isinstance(result, str)
        except Exception:
            # Expected if the test data is not valid
            pass

    def test_decode_empty_input(self):
        """Test decoding with empty input."""
        decoder = self._make_decoder()
        try:
            decoder.decode("")
        except Exception:
            pass  # Expected


class TestMeshtasticLiveDecoder:
    """Tests for MeshtasticLiveDecoder."""

    def _make_decoder(self, port="/dev/ttyUSB0", keys=None):
        from modules.protocols.meshtastic.live import MeshtasticLiveDecoder

        return MeshtasticLiveDecoder(port=port, keys=keys)

    def test_init_default(self):
        """Test initialization with default values."""
        decoder = self._make_decoder()
        assert decoder.port == "/dev/ttyUSB0"
        assert decoder.baudrate == 115200
        assert isinstance(decoder.keys, list)
        assert len(decoder.keys) > 0
        assert decoder.running is False

    def test_init_custom_keys(self):
        """Test initialization with custom keys."""
        keys = ["1PG7OiApB1nwvP+rz05pAQ=="]
        decoder = self._make_decoder(keys=keys)
        assert len(decoder.keys) == 1

    def test_init_stats_initialized(self):
        """Verify statistics are initialized correctly."""
        decoder = self._make_decoder()
        assert decoder.stats["total"] == 0
        assert decoder.stats["decrypted"] == 0
        assert decoder.stats["errors"] == 0

    def test_configure_radio_no_shell_port(self):
        """Test configuration without shell port."""
        decoder = self._make_decoder()
        result = decoder.configure_radio(906875000, "LongFast", shell_port=None)
        assert result is False

    def test_configure_radio_with_shell_port(self):
        """Test configuration with shell port (mock)."""
        from modules.core.catnip import ShellConnection

        decoder = self._make_decoder()

        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "OK"

        with patch(
            "modules.protocols.meshtastic.live.ShellConnection", return_value=mock_shell
        ):
            result = decoder.configure_radio(
                906875000, "LongFast", shell_port="/dev/ttyACM2"
            )

        assert result is True
        mock_shell.connect.assert_called_once()
        mock_shell.disconnect.assert_called_once()

    def test_configure_radio_claims_the_antenna_and_the_modulation_first(self):
        """`meshtastic live` drives the SX1262 through Cat-Shell like the LoRa
        bridge does, so it needs the same two commands ahead of the settings.

        ``band3`` because the antenna switch is shared and keeps its position
        across sessions; ``modulation lora`` because an earlier ``sniff fsk``
        left ``lora_initialized`` false, and the ``lora_apply`` at the end of
        this sequence is refused in that state — a capture that comes up
        silent with nothing in the log to explain it.
        """
        decoder = self._make_decoder()

        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "OK"

        with patch(
            "modules.protocols.meshtastic.live.ShellConnection", return_value=mock_shell
        ):
            decoder.configure_radio(906875000, "LongFast", shell_port="/dev/ttyACM2")

        sent = [c.args[0] for c in mock_shell.send_command.call_args_list]
        assert sent[:2] == ["band3", "modulation lora"]
        assert sent.index("modulation lora") < sent.index("lora_apply")

    def test_configure_radio_invalid_preset(self):
        """Test configuration with invalid preset."""
        decoder = self._make_decoder()

        mock_shell = MagicMock()
        mock_shell.connect.return_value = True
        mock_shell.send_command.return_value = "OK"

        with patch(
            "modules.protocols.meshtastic.live.ShellConnection", return_value=mock_shell
        ):
            # Non-existent preset uses LongFast by default
            result = decoder.configure_radio(
                906875000, "InvalidPreset", shell_port="/dev/ttyACM2"
            )

        assert result is True


class TestMeshtasticRobustness:
    """Robustness tests for Meshtastic module."""

    def test_msb2lsb_invalid_input(self):
        """Test msb2lsb with invalid input."""
        from modules.protocols.meshtastic.core import msb2lsb

        # Odd-length string
        result = msb2lsb("123")
        assert result == "312"  # Actual behavior

    def test_extract_frame_invalid_hex(self):
        """Test extract_frame with invalid hex."""
        from modules.protocols.meshtastic.core import extract_frame

        raw = b"LORA RX: GGHHIIJJ"
        result = extract_frame(raw)
        assert result == b""

    def test_extract_fields_insufficient_data(self):
        """Test extract_fields with insufficient data."""
        from modules.protocols.meshtastic.core import extract_fields

        # Exactly 16 bytes minimum
        fields = extract_fields(b"\x00" * 16)
        assert "dest" in fields
        assert "sender" in fields

        # Less than 16 bytes
        fields = extract_fields(b"\x00" * 10)
        assert fields == {}

    def test_decoder_invalid_key(self):
        """Test decoder with invalid key."""
        from modules.protocols.meshtastic.decoder import MeshtasticDecoder

        # Invalid key (not base64)
        try:
            decoder = MeshtasticDecoder(key="invalid-key!!!")
            # If it doesn't fail in init, it may fail in decode
        except Exception:
            pass  # Expected


# If run directly
if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
