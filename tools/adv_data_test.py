#!/usr/bin/env python3
"""Verify BlueZ accepts a raw 31-byte LE advertising payload via Data."""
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
ADV_PATH = "/org/plugbeacon/rawadv"

TARGET = bytes.fromhex("eeeeeeeeee00")


def raw_props(frame: bytes):
    fields = {}
    i = 0
    while i < len(frame):
        ln = frame[i]
        fields[frame[i + 1]] = frame[i + 2:i + 1 + ln]
        i += ln + 1
    return {
        "Type": dbus.String("peripheral"),
        "Data": dbus.Dictionary(
            {
                dbus.Byte(t): dbus.Array([dbus.Byte(b) for b in v], signature="y")
                for t, v in fields.items()
            },
            signature="yv",
        ),
    }


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
    adapter_path = next(
        str(p) for p, ifaces in om.GetManagedObjects().items() if ADAPTER_IFACE in ifaces
    )
    props = dbus.Interface(bus.get_object(BLUEZ, adapter_path), PROPS_IFACE)
    props.Set(ADAPTER_IFACE, "Powered", dbus.Boolean(True))

    frame = encode(TARGET, 7, 20000, b"\x01\x01\x01\x01", bytes(16))
    print("frame:", len(frame), frame.hex(), flush=True)
    adv_props = raw_props(frame)
    print("data types:", [hex(int(k)) for k in adv_props["Data"].keys()], flush=True)

    class Advertisement(dbus.service.Object):
        @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
        def Get(self, interface, prop):
            print("  read", prop, flush=True)
            return self.GetAll(interface)[prop]

        @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
        def GetAll(self, interface):
            print("  read all", flush=True)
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

    def registered():
        state["ok"] = True
        print("registered OK", flush=True)
        GLib.timeout_add_seconds(5, loop.quit)

    print("registering...", flush=True)
    mgr.RegisterAdvertisement(dbus.ObjectPath(ADV_PATH), {}, reply_handler=registered, error_handler=fail)
    loop.run()
    if "error" in state:
        print("REGISTER FAILED:", state["error"], flush=True)
        return 1
    print("broadcast 5s done", flush=True)

    def unregistered():
        loop.quit()

    mgr.UnregisterAdvertisement(dbus.ObjectPath(ADV_PATH), reply_handler=unregistered, error_handler=fail)
    loop.run()
    print("unregistered" if "error" not in state else f"UNREGISTER FAILED: {state['error']}", flush=True)
    del adv
    return 0


if __name__ == "__main__":
    sys.exit(main())
