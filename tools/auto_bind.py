#!/usr/bin/env python3
"""Wait for the plug's pairing blink to end, then try to bind a virtual remote.

The Tuya SDK opens the remote-pairing window separately from the network
pairing window.  The verified spotlight procedure was: trigger pairing, wait
for the blink to stop, then send the binding frames.  This script watches the
plug's advertised status byte (01 = pairing, 04 = normal) and starts binding as
soon as the blink stops.

Usage:
  python3 tools/auto_bind.py --salt 6172 --wait
  python3 tools/auto_bind.py --salt 6172 --now        # bind immediately

By default it sends the reference light-pair frame:
  cmd 8, params 03 00 01 <salt> 00 00 00 00, target ee:ee:ee:ee:ee:00
Use --variant to pick other candidate layouts.
"""
import argparse
import base64
import json
import sys
from pathlib import Path
import time

import dbus

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from plugbeacon import radio  # noqa: E402
from plugbeacon.beacon import PAIR_KEY, crc, encode, xxtea  # noqa: E402

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

PLUG = "DC:23:4F:4E:BF:05"
BROADCAST = "ee:ee:ee:ee:ee:00"

# Candidate binding payloads.  {salt} is replaced with the 2-byte salt hex.
VARIANTS = {
    # Reference light pair: cmd, kind, group, srand, reserved
    "light":     ("8", "03 00 01 {salt} 00 00 00 00", BROADCAST),
    # Remoter DP pair layout: op=02, group, kind=ff, srand, reserved
    "dp":        ("8", "02 00 ff {salt} 00 00 00 00", BROADCAST),
    "dp_g1":     ("8", "02 01 ff {salt} 00 00 00 00", BROADCAST),
    # Light pair addressed directly at the plug
    "light_mac": ("8", "03 00 01 {salt} 00 00 00 00", PLUG),
    "dp_mac":    ("8", "02 00 ff {salt} 00 00 00 00", PLUG),
    # Group zero variants
    "light_g0":  ("8", "03 00 00 {salt} 00 00 00 00", BROADCAST),
    "dp_g0":     ("8", "02 00 00 {salt} 00 00 00 00", BROADCAST),
}


def adapter(bus):
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
    path = next(str(p) for p, i in om.GetManagedObjects().items() if ADAPTER_IFACE in i)
    return (dbus.Interface(bus.get_object(BLUEZ, path), ADAPTER_IFACE),
            dbus.Interface(bus.get_object(BLUEZ, path), PROPS_IFACE), om)


def plug_state(om):
    """Latest manufacturer-data hex for the plug, or None."""
    for path, interfaces in om.GetManagedObjects().items():
        props = interfaces.get("org.bluez.Device1")
        if not props or str(props.get("Address", "")) != PLUG:
            continue
        mfr = props.get("ManufacturerData") or {}
        for cid, value in mfr.items():
            if int(cid) == 0xD007:
                return bytes(bytearray(value)).hex()
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sender", default="c2:00:00:00:00:01")
    ap.add_argument("--salt", default="6172")
    ap.add_argument("--variant", default="light", choices=sorted(VARIANTS))
    ap.add_argument("--seconds", type=float, default=22.0)
    ap.add_argument("--hold", type=float, default=0.7)
    ap.add_argument("--seq", type=int, default=21000)
    ap.add_argument("--now", action="store_true", help="bind immediately")
    ap.add_argument("--wait", action="store_true", help="wait for 01 -> 04")
    ap.add_argument("--wait-normal", action="store_true",
                    help="wait for status 04 (already pairing now)")
    ap.add_argument("--deadline", type=float, default=600.0,
                    help="max seconds to wait for the initial state")
    args = ap.parse_args()

    sender = bytes.fromhex(args.sender.replace(":", ""))
    salt = bytes.fromhex(args.salt)
    key = xxtea(salt + sender[2:6] + b"TuyaIoT-OS", PAIR_KEY)
    command, param_tpl, target_hex = VARIANTS[args.variant]
    command = int(command)
    params = bytes.fromhex(param_tpl.format(salt=salt.hex()))
    target = bytes.fromhex(target_hex.replace(":", ""))
    print(f"variant={args.variant} cmd={command} target={target.hex()} "
          f"params={params.hex()}", flush=True)
    print(f"sender={sender.hex(':')} salt={salt.hex()} key={key.hex()}", flush=True)

    if not radio.available():
        print("error: beacon-send helper missing", flush=True)
        return 2

    bus = dbus.SystemBus()
    ad, props, om = adapter(bus)
    props.Set(ADAPTER_IFACE, "Powered", dbus.Boolean(True))
    ad.SetDiscoveryFilter({
        "Transport": dbus.String("le"),
        "DuplicateData": dbus.Boolean(True),
        "RSSI": dbus.Int16(-100),
    })
    ad.StartDiscovery()
    print("[scan] discovery started", flush=True)

    try:
        if args.wait:
            print(">>> Trigger pairing now; waiting for status 01 ...", flush=True)
            deadline = time.time() + args.deadline
            saw_pairing = False
            while time.time() < deadline:
                state = plug_state(om)
                if state and state[:2] == "01":
                    saw_pairing = True
                    print(f"[scan] pairing status seen: {state}", flush=True)
                    break
                time.sleep(0.3)
            if not saw_pairing:
                print("error: never saw pairing status", flush=True)
                return 1

        if args.wait or args.wait_normal:
            print(">>> Waiting for the blink to end (status 04) ...", flush=True)
            deadline = time.time() + args.deadline
            normal_since = None
            while time.time() < deadline:
                state = plug_state(om)
                if state and state[:2] == "04":
                    if normal_since is None:
                        normal_since = time.time()
                    elif time.time() - normal_since > 2.0:
                        print(f"[scan] blink ended, status {state}", flush=True)
                        break
                else:
                    normal_since = None
                time.sleep(0.2)
            else:
                print("error: blink never ended", flush=True)
                return 1

        # Reserve a fresh sequence range.
        seq = args.seq
        count = max(1, int(args.seconds / args.hold))
        print(f"[bind] sending {count} binding frames over ~{args.seconds:.0f}s", flush=True)
        for i in range(count):
            frame = encode(target, command, seq + i, params, PAIR_KEY)
            radio.send(sender, frame, hold=args.hold)
            if i % 5 == 0:
                print(f"  bind {i}/{count} seq={seq + i}", flush=True)

        # Watch for a group-manage response addressed to our sender.
        print("[scan] listening for a response to our sender for 6s ...", flush=True)
        sender_b64 = base64.b64encode(sender).decode()
        deadline = time.time() + 6
        found = False
        while time.time() < deadline:
            for path, interfaces in om.GetManagedObjects().items():
                p = interfaces.get("org.bluez.Device1")
                if not p:
                    continue
                name = str(p.get("Name", p.get("Alias", "")))
                if name != sender_b64:
                    continue
                for u in p.get("UUIDs", []):
                    try:
                        import uuid as uuidlib
                        block = uuidlib.UUID(str(u)).bytes[::-1]
                    except Exception:
                        continue
                    for k, label in ((key, "derived"), (PAIR_KEY, "PAIR_KEY")):
                        try:
                            plain = xxtea(block, k, decrypt=True)
                        except Exception:
                            continue
                        if plain[14] == crc(plain[1:14]) and plain[1] == crc(sender):
                            print(f"[RESPONSE] {str(u)} via {label}: "
                                  f"cmd={plain[0]} seq={int.from_bytes(plain[2:5], 'big')} "
                                  f"params={plain[5:14].hex()}", flush=True)
                            found = True
            time.sleep(0.2)
        if not found:
            print("[scan] no group-manage response seen", flush=True)

        # Control test with the derived key.
        base = seq + count + 10
        print("[test] sending ON then OFF with the derived key", flush=True)
        for i in range(3):
            radio.send(sender, encode(target, 7, base + i, b"\x01\x01\x01\x01", key),
                       hold=args.hold)
        time.sleep(2)
        for i in range(3):
            radio.send(sender, encode(target, 7, base + 10 + i, b"\x01\x01\x01\x00", key),
                       hold=args.hold)
        print("[test] done", flush=True)
    finally:
        ad.StopDiscovery()
    return 0


if __name__ == "__main__":
    sys.exit(main())
