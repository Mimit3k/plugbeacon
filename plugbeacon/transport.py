"""BLE transports for the PlugBeacon GUI.

Two backends share one tiny interface:

    scan(on_advert, stop)   watch for Tuya Beacon adverts until stop is set
    send(frame, hold)       advertise one exact 31-byte frame

Linux uses BlueZ over D-Bus for scanning and the raw-HCI ``beacon-send``
helper for transmitting (BlueZ's advertising API cannot express the Tuya
frame).  Windows' WinRT advertising API also rejects the two required AD
types, so Windows can either:

* drive a dedicated USB Bluetooth dongle directly through WinUSB/libusb
  (:class:`UsbHciTransport`, the standalone option), or
* scan with WinRT and send through a Linux radio bridge.

An advert carries a 27-byte Tuya manufacturer payload:

    status(1) | mac(6, display order) | counter(4) | encrypted body(16)
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass

from plugbeacon import paths

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

COMPANY_ID = 0xD007
TARGET = bytes.fromhex("ffffffffffff")   # Tuya broadcast address
SENDER = bytes.fromhex("c20000000001")   # virtual remote address used on air

#: Seconds without a fresh advert before a device is shown as not seen.
STALE_AFTER = 20.0


@dataclass(frozen=True)
class Advert:
    mac: str                 # 12 lowercase hex digits, from the payload
    status: int              # 0x01 pairing, 0x04 ready
    payload: bytes           # the 27 manufacturer bytes
    rssi: int
    seen: float              # time.time() of the last change
    address: str = ""        # adapter-reported address, if different

    @property
    def pairing(self) -> bool:
        return self.status == 0x01

    @property
    def ready(self) -> bool:
        return self.status == 0x04


def parse_manufacturer(data, address: str = "", rssi: int = 0,
                       seen: float | None = None) -> Advert | None:
    """Parse a Tuya manufacturer-data value into an :class:`Advert`.

    BlueZ hands over the value without the company identifier; WinRT includes
    it as the first two little-endian bytes, so strip it when present.
    """
    try:
        payload = bytes(data)
    except (TypeError, ValueError):
        return None
    if len(payload) >= 29 and payload[0:2] == COMPANY_ID.to_bytes(2, "little"):
        payload = payload[2:]
    if len(payload) < 27:
        return None
    payload = payload[:27]
    mac = payload[1:7].hex()
    if len(mac) != 12 or mac == "0" * 12:
        return None
    return Advert(
        mac=mac,
        status=payload[0],
        payload=payload,
        rssi=int(rssi),
        seen=time.time() if seen is None else seen,
        address=str(address or ""),
    )


class TransportError(RuntimeError):
    pass


# --------------------------------------------------------------------- Linux

class LinuxTransport:
    """BlueZ D-Bus discovery plus the raw-HCI ``beacon-send`` transmitter."""

    name = "Linux (BlueZ)"
    can_send = True

    def __init__(self, adapter: str = "hci0"):
        self.adapter_name = adapter

    def available(self) -> tuple[bool, str]:
        try:
            import dbus  # noqa: F401
        except ImportError:
            return False, "python3-dbus is not installed"
        from plugbeacon import radio

        if not radio.available():
            return False, radio.missing_helper_message()
        return True, "BlueZ discovery + raw-HCI transmitter"

    def _setup(self):
        import dbus

        bus = dbus.SystemBus()
        om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
        objects = om.GetManagedObjects()
        preferred = f"/org/bluez/{self.adapter_name}"
        if preferred in objects and ADAPTER_IFACE in objects[preferred]:
            path = preferred
        else:
            path = next(
                (str(p) for p, interfaces in objects.items()
                 if ADAPTER_IFACE in interfaces),
                None,
            )
        if path is None:
            raise TransportError("no Bluetooth adapter found")
        adapter = dbus.Interface(
            bus.get_object(BLUEZ, path), ADAPTER_IFACE)
        props = dbus.Interface(
            bus.get_object(BLUEZ, path), PROPS_IFACE)
        try:
            props.Set(ADAPTER_IFACE, "Powered", dbus.Boolean(True))
        except dbus.DBusException as exc:
            raise TransportError(f"cannot power on {path}: {exc}") from exc
        try:
            adapter.SetDiscoveryFilter({
                "Transport": dbus.String("le"),
                "DuplicateData": dbus.Boolean(True),
                "RSSI": dbus.Int16(-100),
            })
        except dbus.DBusException:
            pass
        return om, adapter

    def scan(self, on_advert, stop: threading.Event) -> None:
        import dbus

        om, adapter = self._setup()
        try:
            adapter.StartDiscovery()
        except dbus.DBusException as exc:
            # Another client may already be discovering; that is fine.
            if "InProgress" not in str(exc) and "AlreadyExists" not in str(exc):
                raise TransportError(f"cannot start discovery: {exc}") from exc

        signatures: dict[str, tuple] = {}
        try:
            while not stop.is_set():
                try:
                    objects = om.GetManagedObjects()
                except dbus.DBusException as exc:
                    raise TransportError(f"BlueZ query failed: {exc}") from exc
                now = time.time()
                for interfaces in objects.values():
                    device = interfaces.get("org.bluez.Device1")
                    if not device:
                        continue
                    manufacturer = device.get("ManufacturerData") or {}
                    for company, value in manufacturer.items():
                        if int(company) != COMPANY_ID:
                            continue
                        try:
                            raw = bytes(bytearray(value))
                        except (TypeError, ValueError):
                            continue
                        address = str(device.get("Address", ""))
                        rssi = int(device.get("RSSI", -127))
                        advert = parse_manufacturer(
                            raw, address=address, rssi=rssi, seen=now)
                        if advert is None:
                            continue
                        # BlueZ keeps cached objects after a device leaves.
                        # Forward an advert only when the payload or RSSI
                        # changed so `seen` reflects a real observation.
                        signature = (advert.payload, advert.rssi, address)
                        if signatures.get(advert.mac) == signature:
                            continue
                        signatures[advert.mac] = signature
                        on_advert(advert)
                stop.wait(0.4)
        finally:
            try:
                adapter.StopDiscovery()
            except dbus.DBusException:
                pass

    def send(self, frame: bytes, hold: float = 0.4) -> None:
        from plugbeacon import radio

        radio.send(SENDER, frame, hold=hold, adapter=self.adapter_name)


# ------------------------------------------------------------------- Windows

class WindowsTransport:
    """WinRT advertisement watcher.

    Windows' ``BluetoothLEAdvertisementPublisher`` rejects the system-reserved
    AD types 0x07 (128-bit service UUIDs) and 0x09 (complete local name) that
    the Tuya frame is built from, so this backend is scan-only.  Use
    :class:`UsbHciTransport` with a dedicated WinUSB dongle for standalone
    control, or :class:`BridgeTransport` for a Linux radio bridge.
    """

    name = "Windows (WinRT scan only)"
    can_send = False

    def available(self) -> tuple[bool, str]:
        try:
            import winrt.windows.devices.bluetooth.advertisement  # noqa: F401
            import winrt.windows.storage.streams  # noqa: F401
        except Exception as exc:
            return False, (
                f"WinRT Bluetooth bindings missing ({exc}); "
                "run: pip install -r requirements-windows-winrt.txt"
            )
        return True, (
            "scanning works, but Windows cannot broadcast Tuya frames "
            "(AD types 0x07/0x09 are reserved) — choose a raw-HCI USB "
            "dongle in Radio… for control, or connect a Linux radio bridge"
        )

    @staticmethod
    def _read_buffer(buffer) -> bytes:
        from winrt.windows.storage.streams import DataReader

        length = int(buffer.length)
        reader = DataReader.from_buffer(buffer)
        try:
            data = reader.read_bytes(length)
            return bytes(data)
        except TypeError:
            data = bytearray(length)
            reader.read_bytes(data)
            return bytes(data)

    def scan(self, on_advert, stop: threading.Event) -> None:
        from winrt.windows.devices.bluetooth.advertisement import (
            BluetoothLEAdvertisementFilter,
            BluetoothLEAdvertisementWatcher,
            BluetoothLEManufacturerData,
            BluetoothLEScanningMode,
        )

        watcher = BluetoothLEAdvertisementWatcher()
        watcher.scanning_mode = BluetoothLEScanningMode.ACTIVE
        try:
            wanted = BluetoothLEManufacturerData()
            wanted.company_id = COMPANY_ID
            advertisement_filter = BluetoothLEAdvertisementFilter()
            advertisement_filter.advertisement.manufacturer_data.append(wanted)
            watcher.advertisement_filter = advertisement_filter
        except Exception:
            # Filtering is an optimisation; scanning still works without it.
            pass

        def received(_sender, args):
            try:
                advertisement = args.advertisement
                for entry in advertisement.manufacturer_data:
                    if int(entry.company_id) != COMPANY_ID:
                        continue
                    raw = self._read_buffer(entry.data)
                    advert = parse_manufacturer(
                        raw, address="", rssi=int(args.raw_signal_strength_in_dbm))
                    if advert is not None:
                        on_advert(advert)
            except Exception:
                # A malformed packet must never stop the watcher.
                pass

        watcher.received += received
        watcher.start()
        try:
            while not stop.wait(0.4):
                pass
        finally:
            try:
                watcher.stop()
            except Exception:
                pass
            try:
                watcher.received -= received
            except Exception:
                pass

    def send(self, frame: bytes, hold: float = 0.4) -> None:
        raise TransportError(
            "Windows cannot broadcast Tuya Beacon frames through its own "
            "adapter because AD types 0x07 and 0x09 are system-reserved. "
            "Choose a raw-HCI USB dongle in the Radio… dialog (bind it to "
            "WinUSB with Zadig), or run `python3 -m plugbeacon.bridge` on a "
            "Linux machine and connect to it with Radio….")


class UsbHciTransport:
    """Standalone Windows (or Linux) raw-HCI transport on a USB dongle.

    The controller is opened on the first :meth:`available` call and then
    shared by the scan thread and command sends.
    """

    name = "USB Bluetooth dongle (raw HCI)"
    can_send = True

    def __init__(self, selection: dict | None = None, log=None):
        self.selection = dict(selection or {})
        self.log = log or (lambda _message: None)
        self._controller = None
        self._message = ""

    def available(self) -> tuple[bool, str]:
        if self._controller is not None:
            return True, self._message
        from plugbeacon.hci_usb import open_controller

        try:
            self._controller = open_controller(self.selection, log=self.log)
        except Exception as exc:
            self._controller = None
            return False, str(exc)
        self._message = f"raw HCI via {self._controller.description}"
        return True, self._message

    def scan(self, on_advert, stop: threading.Event) -> None:
        if self._controller is None:
            raise TransportError("raw-HCI USB dongle is not open")
        self._controller.scan(on_advert, stop)

    def send(self, frame: bytes, hold: float = 0.4) -> None:
        if self._controller is None:
            raise TransportError("raw-HCI USB dongle is not open")
        self._controller.send_frame(frame, hold=hold)

    def close(self) -> None:
        if self._controller is not None:
            try:
                self._controller.close()
            finally:
                self._controller = None


def _windows_hci_config(config: dict) -> dict:
    keys = ("vid", "pid", "serial", "interface", "bus", "address")
    return {key: config[key] for key in keys if key in config}


def get_transport():
    """Return the configured backend.

    A configured radio bridge wins on every platform.  On Windows a raw-HCI
    USB dongle is preferred when one is present (or when the user selected
    one); otherwise the scan-only WinRT watcher is used.  Linux defaults to
    BlueZ, but ``PLUGBEACON_HCI_USB`` selects the USB raw-HCI backend for
    testing.
    """
    from plugbeacon.bridge import BridgeTransport, load_config

    bridge = BridgeTransport.from_config()
    if bridge is not None:
        return bridge

    config = load_config()
    if os.name == "nt" or paths.env("HCI_USB"):
        if config.get("mode") == "hci":
            return UsbHciTransport(_windows_hci_config(config))
        if config.get("mode") != "winrt":
            try:
                from plugbeacon.hci_usb import find_devices
                if find_devices():
                    return UsbHciTransport()
            except Exception:
                pass
        if os.name == "nt":
            return WindowsTransport()
    if os.name == "nt":
        return WindowsTransport()
    return LinuxTransport()
