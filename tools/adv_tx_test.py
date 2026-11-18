#!/usr/bin/env python3
"""Test: broadcast an AK80x-style advert through BlueZ D-Bus.

The frame is Flags + Complete Local Name (base64 group id) + 128-bit Service
UUID (16-byte ciphertext), exactly 31 bytes.
"""
import sys
import time

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
LE_ADV_IFACE = "org.bluez.LEAdvertisingManager1"
ADV_IFACE = "org.bluez.LEAdvertisement1"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

ADV_PATH = "/org/plugbeacon/adv"
TARGET = bytes.fromhex("eeeeeeeeee00")
NAME = "7u7u7u4A"


def uuid_string(onair: bytes) -> str:
    """Build the canonical UUID that BlueZ will emit as `onair` on the air."""
    h = onair[::-1].hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
    adapter_path = next(
        (str(p) for p, ifaces in om.GetManagedObjects().items() if ADAPTER_IFACE in ifaces),
        None,
    )
    props = dbus.Interface(bus.get_object(BLUEZ, adapter_path), PROPS_IFACE)
    props.Set(ADAPTER_IFACE, "Powered", dbus.Boolean(True))

    # on-air UUID = 00 01 02 ... 0f for easy recognition
    onair = bytes(range(16))
    adv_props = {
        "Type": dbus.String("peripheral"),
        "LocalName": dbus.String(NAME),
        "ServiceUUIDs": dbus.Array([dbus.String(uuid_string(onair))], signature="s"),
    }
    print("canonical UUID:", uuid_string(onair))
    print("name:", NAME, "len:", len(NAME))

    class Advertisement(dbus.service.Object):
        @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
        def Get(self, interface, prop):
            print("  read", prop, flush=True)
            return self.GetAll(interface)[prop]

        @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
        def GetAll(self, interface):
            return adv_props

        @dbus.service.method(PROPS_IFACE, in_signature="ssv", out_signature="")
        def Set(self, interface, prop, value):
            raise dbus.exceptions.DBusException("read-only")

        @dbus.service.method(ADV_IFACE, in_signature="", out_signature="")
        def Release(self):
            print("  released", flush=True)

    adv = Advertisement(bus, ADV_PATH)
    mgr = dbus.Interface(bus.get_object(BLUEZ, adapter_path), LE_ADV_IFACE)
    loop = GLib.MainLoop()
    state = {}

    def fail(exc):
        state["error"] = exc
        loop.quit()

    def ok():
        state["ok"] = True
        GLib.timeout_add_seconds(12, loop.quit)

    mgr.RegisterAdvertisement(dbus.ObjectPath(ADV_PATH), {}, reply_handler=ok, error_handler=fail)
    loop.run()
    if "error" in state:
        print("REGISTER FAILED:", state["error"])
        return 1
    print("broadcasting for 12s")
    time.sleep(0)
    mgr.UnregisterAdvertisement(dbus.ObjectPath(ADV_PATH), reply_handler=lambda: loop.quit(), error_handler=fail)
    loop.run()
    print("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
