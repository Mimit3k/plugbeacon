#!/usr/bin/env python3
"""Capture and decode Tuya Beacon advertisements seen on air.

This watches every BLE advertiser BlueZ reports and tries to recognise the
Tuya Beacon virtual-remote frame layout:

    flags AD | local-name AD (base64 target MAC) | 0x07 AD (16-byte XXTEA block)

Frames encrypted with the universal pairing key are decoded directly.  Frames
from an already-paired remote use a key derived from the sender address and a
2-byte salt; those are recovered by trying all 65536 salts.

Usage:
  python3 tools/capture.py [seconds] [--out FILE]

Run this, then operate the plug from the phone app (pair it, or just toggle it)
while the capture is live.
"""
import argparse
import base64
import json
import sys
from pathlib import Path
import time
import uuid as uuidlib

import dbus

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from plugbeacon.beacon import PAIR_KEY, crc, xxtea  # noqa: E402

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

PLUG_MAC = "dc234f4ebf05"
BROADCAST = "eeeeeeeeee00"

SALT_CACHE = {}


def hexbytes(value):
    try:
        return bytes(bytearray(value)).hex()
    except Exception:
        return str(value)


def b64_target(name):
    """Return the 6-byte target MAC if `name` is its 8-char base64 form."""
    if not name or len(name) != 8:
        return None
    try:
        raw = base64.b64decode(name.encode(), validate=True)
    except Exception:
        return None
    return raw if len(raw) == 6 else None


def uuid_bytes(text):
    """Raw little-endian 16 bytes of a 128-bit UUID as found in the AD."""
    try:
        return uuidlib.UUID(text).bytes[::-1]
    except Exception:
        return None


def try_decrypt(block, key, target):
    try:
        plain = xxtea(block, key, decrypt=True)
    except Exception:
        return None
    if len(plain) != 16:
        return None
    if target is not None and plain[1] != crc(target):
        return None
    if plain[14] != crc(plain[1:14]):
        return None
    return {
        "command": plain[0],
        "sequence": int.from_bytes(plain[2:5], "big"),
        "params": plain[5:14].hex(),
        "tp": plain[15],
        "plaintext": plain.hex(),
    }


def recover_salt(block, target, sender):
    """Brute-force the 2-byte salt for a command frame sent by `sender`."""
    if sender in SALT_CACHE:
        candidate = SALT_CACHE[sender]
        info = try_decrypt(block, candidate[1], target)
        if info:
            return candidate[0], candidate[1], info
    prefix = bytes.fromhex(sender.replace(":", ""))[2:6]
    for salt in range(0x10000):
        salt_bytes = salt.to_bytes(2, "big")
        key = xxtea(salt_bytes + prefix + b"TuyaIoT-OS", PAIR_KEY)
        info = try_decrypt(block, key, target)
        if info:
            SALT_CACHE[sender] = (salt_bytes, key)
            return salt_bytes, key, info
    return None


def describe(dev, out):
    address = dev["address"]
    name = dev["name"]
    target = b64_target(name)
    nonstandard = [u for u in dev["uuids"]
                   if not u.endswith("-0000-1000-8000-00805f9b34fb")]
    d007 = any(k.lower() == "0xd007" for k in dev["manufacturer_data"])
    if target is None and not nonstandard and not d007:
        return
    record = dict(dev)
    if target is not None:
        record["target"] = target.hex()
        record["target_is_plug"] = target.hex() == PLUG_MAC
        record["target_is_group"] = target.hex() == BROADCAST
    decoded = []
    for u in dev["uuids"]:
        block = uuid_bytes(u)
        if block is None or u.endswith("-0000-1000-8000-00805f9b34fb"):
            continue
        info = try_decrypt(block, PAIR_KEY, target)
        via = "PAIR_KEY"
        static_random = bytes.fromhex(address.replace(":", ""))[0] & 0xC0 == 0xC0
        if info is None and target is not None and (
                static_random or target.hex() in (PLUG_MAC, BROADCAST)):
            found = recover_salt(block, target, address)
            if found:
                salt, key, info = found
                via = f"salt={salt.hex()} key={key.hex()}"
        if info:
            info["via"] = via
            info["block"] = block.hex()
            decoded.append(info)
    if decoded:
        record["tuya"] = decoded
    out.write(json.dumps({"t": round(time.time(), 3), **record}, sort_keys=True) + "\n")
    out.flush()
    if decoded:
        print(f"[{time.strftime('%H:%M:%S')}] DECODED {address} name={name!r} "
              f"target={record.get('target')} rssi={dev['rssi']}", flush=True)
        for info in decoded:
            print(f"    cmd={info['command']} seq={info['sequence']} "
                  f"params={info['params']} tp={info['tp']} via={info['via']}", flush=True)
    else:
        print(f"[{time.strftime('%H:%M:%S')}] SEEN    {address} name={name!r} "
              f"target={record.get('target')} uuids={nonstandard} "
              f"mfr={dev['manufacturer_data']} rssi={dev['rssi']}", flush=True)


def snapshot(bus):
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
    devices = {}
    for path, interfaces in om.GetManagedObjects().items():
        props = interfaces.get("org.bluez.Device1")
        if not props:
            continue
        devices[str(props.get("Address", path))] = {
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
        }
    return devices


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("seconds", nargs="?", type=float, default=60.0)
    ap.add_argument("--out", default="tuya-capture.jsonl")
    args = ap.parse_args()

    bus = dbus.SystemBus()
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
    path = next(str(p) for p, i in om.GetManagedObjects().items() if ADAPTER_IFACE in i)
    adapter = dbus.Interface(bus.get_object(BLUEZ, path), ADAPTER_IFACE)
    props = dbus.Interface(bus.get_object(BLUEZ, path), PROPS_IFACE)

    props.Set(ADAPTER_IFACE, "Powered", dbus.Boolean(True))
    adapter.SetDiscoveryFilter({
        "Transport": dbus.String("le"),
        "DuplicateData": dbus.Boolean(True),
        "RSSI": dbus.Int16(-100),
    })
    adapter.StartDiscovery()
    print(f"[capture] {path} for {args.seconds:.0f}s -> {args.out}", flush=True)
    print("[capture] operate the plug from the phone app now (pair it or toggle it)", flush=True)

    seen = set()
    with open(args.out, "a") as out:
        deadline = time.time() + args.seconds
        while time.time() < deadline:
            try:
                for dev in snapshot(bus).values():
                    if not dev["rssi"]:
                        continue
                    key = (
                        dev["address"], dev["name"],
                        tuple(dev["uuids"]),
                        tuple(sorted(dev["manufacturer_data"].items())),
                        tuple(sorted(dev["service_data"].items())),
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    describe(dev, out)
            except dbus.DBusException as exc:
                print(f"[warn] {exc}", file=sys.stderr)
            time.sleep(0.15)

    adapter.StopDiscovery()
    print(f"[capture] done; {len(seen)} advertisement variants seen", flush=True)


if __name__ == "__main__":
    main()
