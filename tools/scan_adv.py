#!/usr/bin/env python3
"""Dump raw BLE advertisement data via BlueZ D-Bus (no root required).

Usage: python3 scan_adv.py [seconds]
"""
import json
import sys
import time

import dbus

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"


def hexbytes(value):
    try:
        return bytes(bytearray(value)).hex()
    except Exception:
        return str(value)


def adapter_path(bus):
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
    for path, interfaces in om.GetManagedObjects().items():
        if ADAPTER_IFACE in interfaces:
            return str(path)
    raise SystemExit("No Bluetooth adapter found")


def snapshot(bus):
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
    devices = {}
    for path, interfaces in om.GetManagedObjects().items():
        props = interfaces.get("org.bluez.Device1")
        if not props:
            continue
        key = str(path)
        devices[key] = {
            "address": str(props.get("Address", "")),
            "address_type": str(props.get("AddressType", "")),
            "name": str(props.get("Name", props.get("Alias", ""))),
            "rssi": int(props.get("RSSI", 0)),
            "uuids": [str(u) for u in props.get("UUIDs", [])],
            "manufacturer_data": {
                f"0x{int(k):04x}": hexbytes(v)
                for k, v in props.get("ManufacturerData", {}).items()
            },
            "service_data": {
                str(k): hexbytes(v) for k, v in props.get("ServiceData", {}).items()
            },
            "tx_power": int(props.get("TxPower", 0)) if props.get("TxPower") is not None else None,
        }
    return devices


def main():
    duration = float(sys.argv[1]) if len(sys.argv) > 1 else 20.0
    bus = dbus.SystemBus()
    path = adapter_path(bus)
    adapter = dbus.Interface(bus.get_object(BLUEZ, path), ADAPTER_IFACE)
    props = dbus.Interface(bus.get_object(BLUEZ, path), PROPS_IFACE)

    props.Set(ADAPTER_IFACE, "Powered", dbus.Boolean(True))
    try:
        adapter.SetDiscoveryFilter(
            {
                "Transport": dbus.String("le"),
                "DuplicateData": dbus.Boolean(True),
                "RSSI": dbus.Int16(-100),
            }
        )
    except dbus.DBusException as exc:
        print(f"[warn] discovery filter: {exc}", file=sys.stderr)
    adapter.StartDiscovery()
    print(f"[scan] {path} for {duration:.0f}s ...", file=sys.stderr)

    seen = {}
    deadline = time.time() + duration
    while time.time() < deadline:
        time.sleep(0.4)
        for key, dev in snapshot(bus).items():
            ident = dev["address"]
            if dev["rssi"]:
                seen[ident] = dev

    adapter.StopDiscovery()
    for ident, dev in sorted(seen.items(), key=lambda kv: kv[1]["rssi"], reverse=True):
        dev["path"] = ident
        print(json.dumps(dev, sort_keys=True))


if __name__ == "__main__":
    main()
