#!/usr/bin/env python3
"""BlueZ D-Bus LE advertiser for Tuya Beacon frames (no root required).

A connectable legacy advertisement is registered with a custom local name and
one 128-bit service UUID.  BlueZ puts the name in the scan response and the
UUID in the advertising packet.  The plug's scanner sees both.
"""
import sys
from pathlib import Path

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from plugbeacon.beacon import encode  # noqa: E402

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
LE_ADV_IFACE = "org.bluez.LEAdvertisingManager1"
ADV_IFACE = "org.bluez.LEAdvertisement1"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

TARGET = bytes.fromhex("eeeeeeeeee00")
ADV_PATH = "/org/plugbeacon/advertisement"


def uuid_string(onair: bytes) -> str:
    """Canonical UUID string that BlueZ emits as `onair` on the air."""
    h = onair[::-1].hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def frame_props(frame: bytes) -> dict:
    """Convert a 31-byte AK80x frame into LEAdvertisement1 properties."""
    name = frame[5:13].decode("ascii")
    onair_uuid = frame[15:31]
    return {
        "Type": dbus.String("peripheral"),
        "LocalName": dbus.String(name),
        "ServiceUUIDs": dbus.Array([dbus.String(uuid_string(onair_uuid))], signature="s"),
    }


class Advertisement(dbus.service.Object):
    def __init__(self, bus, path):
        super().__init__(bus, path)
        self.props = {}

    @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface, prop):
        return self.GetAll(interface)[prop]

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        return self.props

    @dbus.service.method(PROPS_IFACE, in_signature="ssv", out_signature="")
    def Set(self, interface, prop, value):
        raise dbus.exceptions.DBusException("read-only")

    @dbus.service.method(ADV_IFACE, in_signature="", out_signature="")
    def Release(self):
        pass


class Advertiser:
    def __init__(self, adapter="hci0"):
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        self.bus = dbus.SystemBus()
        om = dbus.Interface(self.bus.get_object(BLUEZ, "/"), OM_IFACE)
        path = f"/org/bluez/{adapter}"
        if path not in om.GetManagedObjects():
            path = next(
                str(p) for p, i in om.GetManagedObjects().items() if ADAPTER_IFACE in i
            )
        self.adapter_path = path
        props = dbus.Interface(self.bus.get_object(BLUEZ, path), PROPS_IFACE)
        props.Set(ADAPTER_IFACE, "Powered", dbus.Boolean(True))
        self.mgr = dbus.Interface(self.bus.get_object(BLUEZ, path), LE_ADV_IFACE)
        self.adv = Advertisement(self.bus, ADV_PATH)
        self.loop = GLib.MainLoop()
        self.registered = False

    def _call(self, method, *args):
        result = {}

        def ok(*_):
            result["ok"] = True
            self.loop.quit()

        def err(exc):
            result["error"] = exc
            self.loop.quit()

        method(*args, reply_handler=ok, error_handler=err)
        self.loop.run()
        if "error" in result:
            raise result["error"]

    def _hold(self, seconds):
        GLib.timeout_add(max(1, int(seconds * 1000)), self.loop.quit)
        self.loop.run()

    def start(self, props):
        if self.registered:
            self.stop()
        self.adv.props = props
        self._call(self.mgr.RegisterAdvertisement, dbus.ObjectPath(ADV_PATH), {})
        self.registered = True

    def stop(self):
        if not self.registered:
            return
        self._call(self.mgr.UnregisterAdvertisement, dbus.ObjectPath(ADV_PATH))
        self.registered = False

    def send(self, frame, hold=0.7):
        self.start(frame_props(frame))
        try:
            self._hold(hold)
        finally:
            self.stop()


def command_frame(seq, datapoints, key):
    return encode(TARGET, 7, seq, datapoints, key)


def binding_key(sender: bytes, salt: bytes) -> bytes:
    from plugbeacon.beacon import xxtea

    return xxtea(salt + sender[2:6] + b"TuyaIoT-OS", b"jngwRugsvwtGN00a")
