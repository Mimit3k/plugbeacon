#!/usr/bin/env python3
"""Check whether this adapter/BlueZ can broadcast custom LE advertisements.

Registers a harmless test advertisement (company ID 0xffff, payload 'test')
for a few seconds. No root is needed: bluetoothd does the broadcasting.
"""
import sys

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

ADV_PATH = "/org/plugbeacon/testadv"
ADV_PROPS = {
    "Type": dbus.String("peripheral"),
    "ManufacturerData": dbus.Dictionary(
        {dbus.UInt16(0xFFFF): dbus.Array([0x74, 0x65, 0x73, 0x74], signature="y")},
        signature="qv",
    ),
}


class Advertisement(dbus.service.Object):
    @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface, prop):
        print(f"  bluetoothd read {prop}", flush=True)
        return self.GetAll(interface)[prop]

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface):
        print("  bluetoothd read all properties", flush=True)
        return ADV_PROPS

    @dbus.service.method(PROPS_IFACE, in_signature="ssv", out_signature="")
    def Set(self, interface, prop, value):
        raise dbus.exceptions.DBusException("read-only")

    @dbus.service.method(ADV_IFACE, in_signature="", out_signature="")
    def Release(self):
        print("  advertisement released", flush=True)


def main():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
    adapter_path = next(
        (str(p) for p, ifaces in om.GetManagedObjects().items() if ADAPTER_IFACE in ifaces),
        None,
    )
    if not adapter_path:
        raise SystemExit("no adapter")

    props = dbus.Interface(bus.get_object(BLUEZ, adapter_path), PROPS_IFACE)
    props.Set(ADAPTER_IFACE, "Powered", dbus.Boolean(True))
    print("SupportedInstances:", int(props.Get(LE_ADV_IFACE, "SupportedInstances")), flush=True)
    print("SupportedIncludes:", [str(x) for x in props.Get(LE_ADV_IFACE, "SupportedIncludes")], flush=True)

    adv = Advertisement(bus, ADV_PATH)
    print("exported on", bus.get_unique_name(), ADV_PATH, flush=True)
    mgr = dbus.Interface(bus.get_object(BLUEZ, adapter_path), LE_ADV_IFACE)

    loop = GLib.MainLoop()
    state = {}

    def fail(exc):
        state["error"] = exc
        loop.quit()

    def registered():
        state["ok"] = True
        GLib.timeout_add_seconds(5, loop.quit)

    print("registering ...", flush=True)
    mgr.RegisterAdvertisement(dbus.ObjectPath(ADV_PATH), {}, reply_handler=registered, error_handler=fail)
    loop.run()

    if "error" in state:
        print("REGISTER FAILED:", state["error"], flush=True)
        sys.exit(1)

    print("registered and broadcasting for 5s", flush=True)

    def unregistered():
        loop.quit()

    mgr.UnregisterAdvertisement(dbus.ObjectPath(ADV_PATH), reply_handler=unregistered, error_handler=fail)
    loop.run()
    if "error" in state:
        print("UNREGISTER FAILED:", state["error"], flush=True)
    else:
        print("unregistered OK", flush=True)


if __name__ == "__main__":
    main()
