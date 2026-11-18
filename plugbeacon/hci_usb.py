"""Raw HCI over USB — standalone Bluetooth on Windows (and Linux for tests).

Windows' WinRT advertising API rejects the two AD types a Tuya Beacon frame is
made from (0x07 and 0x09), so a Windows-only installation cannot use the
built-in Bluetooth stack to transmit.  This module drives a *dedicated* USB
Bluetooth dongle directly through WinUSB/libusb instead, using the HCI USB
transport.  It performs LE scanning and legacy advertising itself, so no Linux
bridge and no Windows Bluetooth stack are involved.

Requirements on Windows:

* a USB Bluetooth dongle (a second, cheap CSR/Realtek dongle is ideal);
* its driver bound to WinUSB with Zadig;
* ``pyusb`` and ``libusb-package`` from ``requirements-windows.txt``.

The dongle then disappears from Windows' normal Bluetooth settings — that is
expected, because this app owns it.  The laptop's built-in adapter cannot be
used this way; Windows keeps it for the Bluetooth stack.

Protocol notes (Bluetooth Core spec, HCI USB Transport Layer):

* HCI commands go out as a class control transfer (request type 0x20,
  request 0, value 0, index 0).
* HCI events arrive on the interrupt IN endpoint, *without* the 0x04 HCI
  packet indicator, and may be split across several USB packets.
* ACL bulk endpoints are unused; Tuya Beacon only needs advertising/scanning.

The code is also usable on Linux (with the kernel driver detached) which is
how the HCI framing is tested on real hardware; the GUI only selects it on
Windows or when ``PLUGBEACON_HCI_USB`` is set.
"""
from __future__ import annotations

import errno
import struct
import threading
import time
from dataclasses import dataclass

try:  # imported lazily enough that Linux GUI installs without pyusb work
    import usb.core
    import usb.util
except ImportError:  # pragma: no cover - exercised on hosts without pyusb
    usb = None

# --------------------------------------------------------------------- HCI
HCI_RESET = 0x0C03
HCI_SET_EVENT_MASK = 0x0C01
HCI_LE_SET_EVENT_MASK = 0x2001
HCI_LE_SET_RANDOM_ADDRESS = 0x2005
HCI_LE_SET_ADVERTISING_PARAMETERS = 0x2006
HCI_LE_SET_ADVERTISING_DATA = 0x2008
HCI_LE_SET_SCAN_RESPONSE_DATA = 0x2009
HCI_LE_SET_ADVERTISING_ENABLE = 0x200A
HCI_LE_SET_SCAN_PARAMETERS = 0x200B
HCI_LE_SET_SCAN_ENABLE = 0x200C

EVT_COMMAND_COMPLETE = 0x0E
EVT_COMMAND_STATUS = 0x0F
EVT_LE_META = 0x3E

LE_ADVERTISING_REPORT = 0x02
LE_EXTENDED_ADVERTISING_REPORT = 0x0D

#: Virtual remote address used on air (same value as the Linux transmitter).
SENDER = bytes.fromhex("c20000000001")
#: Controller event mask: Command Complete/Status, Hardware Error, LE Meta.
EVENT_MASK = (1 << 14) | (1 << 15) | (1 << 16) | (1 << 62)
#: LE event mask: LE Advertising Report.
LE_EVENT_MASK = 1 << 1

STATUS_NAMES = {
    0x00: "success",
    0x01: "unknown HCI command",
    0x02: "unknown connection identifier",
    0x03: "hardware failure",
    0x05: "authentication failure",
    0x06: "PIN or key missing",
    0x07: "memory capacity exceeded",
    0x08: "connection timeout",
    0x0B: "ACL connection already exists",
    0x0C: "command disallowed",
    0x0D: "rejected: limited resources",
    0x0E: "rejected: security reasons",
    0x12: "command not supported",
    0x13: "invalid HCI command parameters",
    0x16: "remote user terminated connection",
    0x17: "remote device terminated: low resources",
    0x18: "remote device terminated: power off",
    0x19: "local host terminated connection",
    0x1A: "repeated attempts",
    0x1B: "pairing not allowed",
    0x1C: "unknown LMP PDU",
    0x1D: "unsupported remote feature",
    0x3A: "controller busy",
}


class HciError(RuntimeError):
    """The USB dongle could not be opened or the HCI link failed."""


class HciCommandError(HciError):
    def __init__(self, opcode: int, status: int):
        self.opcode = opcode
        self.status = status
        detail = STATUS_NAMES.get(status, "unknown error")
        super().__init__(
            f"HCI command 0x{opcode:04x} failed: 0x{status:02x} ({detail})")


# ----------------------------------------------------------- packet builders
def command_packet(opcode: int, params: bytes = b"") -> bytes:
    if len(params) > 255:
        raise ValueError("HCI parameters too long")
    return struct.pack("<HB", opcode, len(params)) + bytes(params)


def random_address(address: bytes = SENDER) -> bytes:
    """HCI expects random addresses least-significant byte first."""
    if len(address) != 6:
        raise ValueError("address must be 6 bytes")
    return bytes(reversed(address))


def scan_parameters(interval: int = 0x0060, window: int = 0x0030,
                    scan_type: int = 0x00, own_address_type: int = 0x01,
                    filter_policy: int = 0x00) -> bytes:
    return struct.pack("<BHHBB", scan_type, interval, window,
                       own_address_type, filter_policy)


def advertising_parameters(interval: int = 0x0020, adv_type: int = 0x00,
                           own_address_type: int = 0x01,
                           channel_map: int = 0x07) -> bytes:
    return struct.pack(
        "<HHBBB6sBB", interval, interval, adv_type, own_address_type,
        0x00, b"\x00" * 6, channel_map, 0x00)


def advertising_data(frame: bytes) -> bytes:
    if len(frame) != 31:
        raise ValueError("frame must be 31 bytes")
    return bytes([len(frame)]) + frame


def scan_response_data(data: bytes = b"") -> bytes:
    if len(data) > 31:
        raise ValueError("scan response is limited to 31 bytes")
    return bytes([len(data)]) + data.ljust(31, b"\x00")


class EventParser:
    """Reassemble HCI events from arbitrarily split USB interrupt packets."""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        self.buffer.extend(data)
        events = []
        while len(self.buffer) >= 2:
            length = self.buffer[1]
            total = 2 + length
            if len(self.buffer) < total:
                break
            events.append(bytes(self.buffer[:total]))
            del self.buffer[:total]
        # A broken controller must not grow this buffer without bound.
        if len(self.buffer) > 4096:
            self.buffer.clear()
        return events


def parse_command_response(event: bytes):
    """Return ``(opcode, status)`` for a command response, else ``None``."""
    if len(event) < 6:
        return None
    if event[0] == EVT_COMMAND_COMPLETE:
        opcode = event[3] | (event[4] << 8)
        return opcode, event[5]
    if event[0] == EVT_COMMAND_STATUS:
        opcode = event[4] | (event[5] << 8)
        return opcode, event[2]
    return None


def parse_advertising_reports(event: bytes):
    """Yield ``(advertising_data, rssi)`` from an LE meta event."""
    if len(event) < 4 or event[0] != EVT_LE_META:
        return
    subevent = event[2]
    data = event[3:]
    if subevent == LE_ADVERTISING_REPORT:
        if not data:
            return
        count = data[0]
        offset = 1
        for _ in range(count):
            # event_type, address_type, address (6), data_len, data, rssi
            if offset + 9 > len(data):
                return
            offset += 2
            offset += 6
            length = data[offset]
            offset += 1
            if offset + length + 1 > len(data):
                return
            adv_data = data[offset:offset + length]
            offset += length
            rssi = data[offset]
            offset += 1
            yield adv_data, (rssi - 256 if rssi >= 128 else rssi)
    elif subevent == LE_EXTENDED_ADVERTISING_REPORT:
        if not data:
            return
        count = data[0]
        offset = 1
        for _ in range(count):
            # event_type (2), address_type, address (6), primary PHY,
            # secondary PHY, SID, tx_power, rssi, periodic interval (2),
            # direct address type, direct address (6), data_len, data
            header = 2 + 1 + 6 + 1 + 1 + 1 + 1 + 1 + 2 + 1 + 6
            if offset + header + 1 > len(data):
                return
            rssi = data[offset + 13]
            offset += header
            length = data[offset]
            offset += 1
            if offset + length > len(data):
                return
            adv_data = data[offset:offset + length]
            offset += length
            yield adv_data, (rssi - 256 if rssi >= 128 else rssi)


def manufacturer_payload(advertising_data: bytes, company_id: int = 0xD007):
    """Find the Tuya company-id AD structure in an advertising PDU."""
    offset = 0
    while offset < len(advertising_data):
        length = advertising_data[offset]
        if length == 0:
            break
        if offset + length + 1 > len(advertising_data):
            break
        ad_type = advertising_data[offset + 1]
        payload = advertising_data[offset + 2:offset + length + 1]
        if ad_type == 0xFF and len(payload) >= 2:
            found = payload[0] | (payload[1] << 8)
            if found == company_id:
                return payload
        offset += length + 1
    return None


# --------------------------------------------------------------- USB access
@dataclass(frozen=True)
class HciDeviceInfo:
    vid: int
    pid: int
    bus: int
    address: int
    serial: str
    product: str
    interface: int

    @property
    def label(self) -> str:
        name = self.product or self.serial or "Bluetooth dongle"
        return f"{name} ({self.vid:04x}:{self.pid:04x})"

    def to_config(self) -> dict:
        return {
            "vid": self.vid,
            "pid": self.pid,
            "bus": self.bus,
            "address": self.address,
            "serial": self.serial,
            "interface": self.interface,
        }


def _backend():
    if usb is None:
        return None
    try:
        from usb.backend import libusb1
    except ImportError:
        return None
    try:
        import libusb_package
    except ImportError:
        return libusb1.get_backend()
    try:
        backend = libusb1.get_backend(
            find_library=libusb_package.find_library)
    except Exception:
        backend = None
    return backend or libusb1.get_backend()


def _endpoint(intf, direction, kind):
    for endpoint in intf:
        if (usb.util.endpoint_direction(endpoint.bEndpointAddress) == direction
                and usb.util.endpoint_type(endpoint.bmAttributes) == kind):
            return endpoint
    return None


def _is_hci_interface(intf) -> bool:
    # Standard Bluetooth (E0/01/01) or a vendor-specific HCI interface such as
    # Broadcom's FF/01/01.  Both expose an interrupt IN + bulk OUT pair.
    bluetooth = (
        (intf.bInterfaceClass == 0xE0 and intf.bInterfaceSubClass == 0x01
         and intf.bInterfaceProtocol == 0x01)
        or (intf.bInterfaceClass == 0xFF and intf.bInterfaceSubClass == 0x01
            and intf.bInterfaceProtocol == 0x01)
    )
    if not bluetooth:
        return False
    endpoints = list(intf)
    return (
        any(usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN
            and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_INTR
            for e in endpoints)
        and any(usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT
                and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK
                for e in endpoints)
    )


def _string(device, attribute: str) -> str:
    try:
        value = getattr(device, attribute)
        return str(value) if value else ""
    except Exception:
        return ""


def find_devices() -> list[HciDeviceInfo]:
    """List USB interfaces that look like a raw-HCI Bluetooth controller."""
    if usb is None:
        raise HciError(
            "pyusb is not installed; run: pip install -r requirements-windows.txt")
    backend = _backend()
    if backend is None:
        raise HciError(
            "libusb backend not found; install libusb-package (see "
            "requirements-windows.txt)")
    try:
        found = usb.core.find(find_all=True, backend=backend)
    except Exception as exc:
        raise HciError(f"cannot enumerate USB devices: {exc}") from exc
    infos: list[HciDeviceInfo] = []
    for device in found:
        # Only a dongle that libusb can actually open is usable.  On Windows
        # this filters out the built-in adapter (owned by the Windows
        # Bluetooth stack); on Linux it filters out interfaces this user may
        # not access.  Probing the active configuration opens the device
        # briefly and closes it again.
        try:
            device.get_active_configuration()
        except Exception:
            continue
        # Iterate the cached descriptors; the probe above already warmed them.
        try:
            configurations = list(device)
        except Exception:
            continue
        for config in configurations:
            for intf in config:
                if _is_hci_interface(intf):
                    infos.append(HciDeviceInfo(
                        vid=int(device.idVendor),
                        pid=int(device.idProduct),
                        bus=int(device.bus),
                        address=int(device.address),
                        serial=_string(device, "serial_number"),
                        product=_string(device, "product"),
                        interface=int(intf.bInterfaceNumber),
                    ))
                    break
            else:
                continue
            break
    return infos


def _pick_device(selection: dict):
    infos = find_devices()
    if not infos:
        raise HciError(
            "no raw-HCI USB dongle found.  Bind a dedicated Bluetooth dongle "
            "to WinUSB with Zadig, then reconnect it here.")
    if selection.get("vid") is not None and selection.get("pid") is not None:
        wanted_vid = int(selection["vid"])
        wanted_pid = int(selection["pid"])
        candidates = [i for i in infos
                      if i.vid == wanted_vid and i.pid == wanted_pid]
        if selection.get("serial"):
            candidates = [i for i in candidates
                          if i.serial == str(selection["serial"])]
        if selection.get("interface") is not None:
            candidates = [i for i in candidates
                          if i.interface == int(selection["interface"])]
        if not candidates:
            raise HciError(
                f"selected dongle {wanted_vid:04x}:{wanted_pid:04x} is not "
                "present; reconnect it or choose another device")
        return candidates[0]
    return infos[0]


def open_controller(selection: dict | None = None, log=None):
    """Open the configured (or first) raw-HCI USB dongle."""
    if usb is None:
        raise HciError(
            "pyusb is not installed; run: pip install -r requirements-windows.txt")
    selection = selection or {}
    info = _pick_device(selection)
    backend = _backend()
    try:
        devices = list(usb.core.find(
            find_all=True, idVendor=info.vid, idProduct=info.pid,
            backend=backend))
    except Exception as exc:
        raise HciError(f"cannot enumerate USB devices: {exc}") from exc
    device = None
    for candidate in devices:
        try:
            if int(candidate.bus) != info.bus or int(candidate.address) != info.address:
                continue
        except Exception:
            pass
        device = candidate
        break
    if device is None and devices:
        device = devices[0]
    if device is None:
        raise HciError("the selected dongle disappeared")
    controller = HciUsbController(device, interface=info.interface, log=log)
    controller.open()
    controller.description = info.label
    return controller


class HciUsbController:
    """HCI command/event engine plus the USB transport for one dongle."""

    def __init__(self, device, interface: int = 0, log=None):
        self.device = device
        self.interface = int(interface)
        self.description = "USB Bluetooth dongle"
        self._log = log or (lambda _message: None)
        self._parser = EventParser()
        self._reader = None
        self._stop = threading.Event()
        self._reader_error: Exception | None = None
        self._detached = False

        self._command_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._pending_opcode = None
        self._pending_status = None
        self._pending_event = threading.Event()

        self._scan_callback = None
        self._scan_wanted = False
        self._scan_enabled = False
        self._advertising = False
        self._initialized = False

        self._ep_event = None
        self._ep_acl_out = None
        self._ep_acl_in = None

    # -- lifecycle --------------------------------------------------------
    def open(self) -> None:
        self._open_usb()
        self._start_reader()
        try:
            self._initialize()
        except Exception:
            self.close()
            raise

    def _open_usb(self) -> None:
        if usb is None:
            raise HciError("pyusb is not available")
        try:
            if self.device.is_kernel_driver_active(self.interface):
                self.device.detach_kernel_driver(self.interface)
                self._detached = True
        except (NotImplementedError, usb.core.USBError):
            pass
        try:
            self.device.set_configuration()
        except (usb.core.USBError, NotImplementedError):
            pass
        try:
            self.device.claim_interface(self.interface)
        except usb.core.USBError as exc:
            raise HciError(f"cannot claim USB interface: {exc}") from exc
        try:
            config = self.device.get_active_configuration()
            intf = config[(self.interface, 0)]
        except Exception as exc:
            raise HciError(f"cannot read USB configuration: {exc}") from exc
        self._ep_event = _endpoint(
            intf, usb.util.ENDPOINT_IN, usb.util.ENDPOINT_TYPE_INTR)
        self._ep_acl_out = _endpoint(
            intf, usb.util.ENDPOINT_OUT, usb.util.ENDPOINT_TYPE_BULK)
        self._ep_acl_in = _endpoint(
            intf, usb.util.ENDPOINT_IN, usb.util.ENDPOINT_TYPE_BULK)
        if self._ep_event is None:
            raise HciError("USB interface has no interrupt IN endpoint")

    def _start_reader(self) -> None:
        self._stop.clear()
        self._reader = threading.Thread(
            target=self._reader_loop, name="plugbeacon-hci", daemon=True)
        self._reader.start()

    def _reader_loop(self) -> None:
        while not self._stop.is_set():
            try:
                data = self._ep_event.read(512, timeout=200)
            except usb.core.USBTimeoutError:
                continue
            except usb.core.USBError as exc:
                # Some pyusb/backend combinations raise a plain USBError for
                # a timeout instead of USBTimeoutError.
                if getattr(exc, "errno", None) == errno.ETIMEDOUT:
                    continue
                if not self._stop.is_set():
                    self._reader_error = exc
                    self._pending_event.set()
                break
            except Exception as exc:  # controller unplugged or link error
                if not self._stop.is_set():
                    self._reader_error = exc
                    self._pending_event.set()
                break
            if not data:
                continue
            for event in self._parser.feed(bytes(data)):
                self._handle_event(event)

    def _handle_event(self, event: bytes) -> None:
        response = parse_command_response(event)
        if response is not None:
            opcode, status = response
            if opcode == self._pending_opcode:
                self._pending_status = status
                self._pending_event.set()
            return
        if event[0] == EVT_LE_META:
            self._handle_le_meta(event)

    def _handle_le_meta(self, event: bytes) -> None:
        callback = self._scan_callback
        if callback is None:
            return
        from plugbeacon.transport import parse_manufacturer
        for advertising_data, rssi in parse_advertising_reports(event):
            payload = manufacturer_payload(advertising_data)
            if payload is None:
                continue
            advert = parse_manufacturer(payload, rssi=rssi)
            if advert is not None:
                try:
                    callback(advert)
                except Exception:
                    pass

    def close(self) -> None:
        # Stop advertising/scanning while the reader thread is still running,
        # so the controller sees the disable commands and acknowledges them.
        try:
            if self._advertising:
                self.send_command(HCI_LE_SET_ADVERTISING_ENABLE, b"\x00",
                                  allow_disallowed=True)
                self._advertising = False
            if self._scan_enabled:
                self.send_command(HCI_LE_SET_SCAN_ENABLE, b"\x00\x00",
                                  allow_disallowed=True)
                self._scan_enabled = False
        except Exception:
            pass
        self._stop.set()
        if self._reader is not None:
            self._reader.join(timeout=1.5)
            self._reader = None
        self._close_usb()

    def _close_usb(self) -> None:
        try:
            self.device.release_interface(self.interface)
        except Exception:
            pass
        if self._detached:
            try:
                self.device.attach_kernel_driver(self.interface)
            except Exception:
                pass
            self._detached = False
        try:
            usb.util.dispose_resources(self.device)
        except Exception:
            pass

    # -- HCI commands -----------------------------------------------------
    def _transfer(self, packet: bytes) -> None:
        self.device.ctrl_transfer(
            0x20, 0x00, 0x0000, 0x0000, packet, timeout=1000)

    def send_command(self, opcode: int, params: bytes = b"",
                     allow_disallowed: bool = False,
                     timeout: float = 2.0) -> int:
        with self._command_lock:
            if self._reader_error is not None:
                raise HciError(f"HCI reader stopped: {self._reader_error}")
            self._pending_opcode = opcode
            self._pending_status = None
            self._pending_event.clear()
            try:
                self._transfer(command_packet(opcode, params))
            except Exception as exc:
                self._pending_opcode = None
                raise HciError(
                    f"USB control transfer failed for 0x{opcode:04x}: {exc}"
                ) from exc
            if not self._pending_event.wait(timeout):
                self._pending_opcode = None
                if self._reader_error is not None:
                    raise HciError(f"HCI reader stopped: {self._reader_error}")
                raise HciError(f"HCI command 0x{opcode:04x} timed out")
            status = self._pending_status
            self._pending_opcode = None
            if status != 0x00:
                if allow_disallowed and status == 0x0C:
                    return status
                raise HciCommandError(opcode, status)
            return status

    def _initialize(self) -> None:
        self.send_command(HCI_RESET, timeout=5.0)
        try:
            self.send_command(HCI_SET_EVENT_MASK,
                              struct.pack("<Q", EVENT_MASK))
        except HciCommandError as exc:
            if exc.status not in (0x12, 0x13):
                raise
            # Older controllers may not know the LE Meta Event bit.
            self.send_command(
                HCI_SET_EVENT_MASK,
                struct.pack("<Q", (1 << 14) | (1 << 15) | (1 << 16)))
        self.send_command(HCI_LE_SET_EVENT_MASK,
                          struct.pack("<Q", LE_EVENT_MASK))
        self.send_command(HCI_LE_SET_RANDOM_ADDRESS, random_address())
        self.send_command(HCI_LE_SET_SCAN_PARAMETERS, scan_parameters())
        self.send_command(HCI_LE_SET_ADVERTISING_PARAMETERS,
                          advertising_parameters())
        self.send_command(HCI_LE_SET_SCAN_RESPONSE_DATA, scan_response_data())
        self._initialized = True
        self._log("raw-HCI controller initialized")

    def _set_scan_enable(self, enabled: bool) -> None:
        self.send_command(HCI_LE_SET_SCAN_ENABLE,
                          bytes([1 if enabled else 0, 0x00]))
        self._scan_enabled = bool(enabled)

    # -- public radio API -------------------------------------------------
    def scan(self, on_advert, stop: threading.Event) -> None:
        if not self._initialized:
            raise HciError("raw-HCI controller is not initialized")
        self._scan_callback = on_advert
        self._scan_wanted = True
        try:
            self._set_scan_enable(True)
            while not stop.is_set():
                stop.wait(0.5)
        finally:
            self._scan_wanted = False
            self._scan_callback = None
            try:
                if self._scan_enabled:
                    self._set_scan_enable(False)
            except HciError:
                pass

    def send_frame(self, frame: bytes, hold: float = 0.4) -> None:
        if len(frame) != 31:
            raise ValueError("frame must be 31 bytes")
        if not self._initialized:
            raise HciError("raw-HCI controller is not initialized")
        with self._send_lock:
            paused = False
            if self._reader_error is not None:
                raise HciError(f"HCI reader stopped: {self._reader_error}")
            # Make sure a previous interrupted send did not leave advertising on.
            try:
                self.send_command(HCI_LE_SET_ADVERTISING_ENABLE, b"\x00",
                                  allow_disallowed=True)
                self._advertising = False
            except HciError:
                pass
            try:
                self._set_advertising_data(frame)
                try:
                    self.send_command(HCI_LE_SET_ADVERTISING_ENABLE, b"\x01")
                except HciCommandError as exc:
                    if exc.status != 0x0C or not self._scan_enabled:
                        raise
                    # A few controllers cannot scan and advertise at the same
                    # time.  Pause scanning for the duration of this command.
                    self._set_scan_enable(False)
                    paused = True
                    self._set_advertising_data(frame)
                    self.send_command(HCI_LE_SET_ADVERTISING_ENABLE, b"\x01")
                self._advertising = True
                time.sleep(max(0.05, min(float(hold), 10.0)))
            finally:
                if self._advertising:
                    try:
                        self.send_command(HCI_LE_SET_ADVERTISING_ENABLE,
                                          b"\x00", allow_disallowed=True)
                    except HciError:
                        pass
                    self._advertising = False
                if paused and self._scan_wanted:
                    try:
                        self._set_scan_enable(True)
                    except HciError:
                        pass

    def _set_advertising_data(self, frame: bytes) -> None:
        self.send_command(HCI_LE_SET_SCAN_RESPONSE_DATA, scan_response_data())
        self.send_command(HCI_LE_SET_ADVERTISING_DATA, advertising_data(frame))
