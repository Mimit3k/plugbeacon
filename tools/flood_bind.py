#!/usr/bin/env python3
"""Flood candidate binding frames from the moment the plug boots.

The Tuya SDK's remote-pairing window is short and may run from power-up,
while the provisioning blink can last minutes.  This script waits for the
plug's pairing status (`01`) and then continuously sends binding frames for a
list of candidate layouts, interleaving ON commands so a successful bind is
visible as the plug turning on and staying on.

Usage:
  python3 tools/flood_bind.py --seconds 240
  python3 tools/flood_bind.py --variants dp,light,light_mac,dp_mac

Watch the plug.  When it turns on, note the time (or just tell me); the log
records which variant was active.
"""
import argparse
import sys
from pathlib import Path
import time

import dbus

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from plugbeacon import radio  # noqa: E402
from plugbeacon.beacon import PAIR_KEY, encode, xxtea  # noqa: E402

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

PLUG = "DC:23:4F:4E:BF:05"
BROADCAST = "ee:ee:ee:ee:ee:00"

VARIANTS = {
    "light":     ("8", "03 00 01 {salt} 00 00 00 00", BROADCAST),
    "dp":        ("8", "02 00 ff {salt} 00 00 00 00", BROADCAST),
    "dp_g1":     ("8", "02 01 ff {salt} 00 00 00 00", BROADCAST),
    "light_mac": ("8", "03 00 01 {salt} 00 00 00 00", PLUG),
    "dp_mac":    ("8", "02 00 ff {salt} 00 00 00 00", PLUG),
    "light_g0":  ("8", "03 00 00 {salt} 00 00 00 00", BROADCAST),
    "dp_g0":     ("8", "02 00 00 {salt} 00 00 00 00", BROADCAST),
}


def adapter(bus):
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
    path = next(str(p) for p, i in om.GetManagedObjects().items() if ADAPTER_IFACE in i)
    return (dbus.Interface(bus.get_object(BLUEZ, path), ADAPTER_IFACE),
            dbus.Interface(bus.get_object(BLUEZ, path), PROPS_IFACE), om)


def plug_state(om):
    for path, interfaces in om.GetManagedObjects().items():
        props = interfaces.get("org.bluez.Device1")
        if not props or str(props.get("Address", "")) != PLUG:
            continue
        for cid, value in (props.get("ManufacturerData") or {}).items():
            if int(cid) == 0xD007:
                return bytes(bytearray(value)).hex()
    return None


def key_for(sender, salt):
    return xxtea(salt + sender[2:6] + b"TuyaIoT-OS", PAIR_KEY)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sender", default="c2:00:00:00:00:01")
    ap.add_argument("--salt", default="6172")
    ap.add_argument("--variants", default="dp,light,light_mac,dp_mac")
    ap.add_argument("--phase", type=float, default=50.0,
                    help="seconds per candidate layout")
    ap.add_argument("--seconds", type=float, default=240.0,
                    help="maximum total seconds")
    ap.add_argument("--hold", type=float, default=0.7)
    ap.add_argument("--seq", type=int, default=22000)
    ap.add_argument("--now", action="store_true")
    ap.add_argument("--deadline", type=float, default=600.0)
    args = ap.parse_args()

    sender = bytes.fromhex(args.sender.replace(":", ""))
    salt = bytes.fromhex(args.salt)
    key = key_for(sender, salt)
    names = [n.strip() for n in args.variants.split(",") if n.strip()]
    for n in names:
        if n not in VARIANTS:
            ap.error(f"unknown variant {n}")
    print(f"sender={sender.hex(':')} salt={salt.hex()} key={key.hex()}", flush=True)
    print(f"candidates={names} phase={args.phase:.0f}s total={args.seconds:.0f}s", flush=True)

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
        if not args.now:
            print(">>> Power-cycle / trigger pairing now; waiting for status 01 ...",
                  flush=True)
            deadline = time.time() + args.deadline
            while time.time() < deadline:
                state = plug_state(om)
                if state and state[:2] == "01":
                    print(f"[scan] pairing status seen: {state}", flush=True)
                    break
                time.sleep(0.25)
            else:
                print("error: never saw pairing status", flush=True)
                return 1

        start = time.time()
        seq = args.seq
        phase_index = 0
        phase_start = time.time()
        frame_in_phase = 0
        command, param_tpl, target_hex = VARIANTS[names[0]]
        command = int(command)
        target = bytes.fromhex(target_hex.replace(":", ""))
        params = bytes.fromhex(param_tpl.format(salt=salt.hex()))
        print(f"[phase] variant={names[0]} cmd={command} target={target.hex()} "
              f"params={params.hex()}", flush=True)

        while time.time() - start < args.seconds:
            now = time.time()
            if now - phase_start > args.phase and phase_index + 1 < len(names):
                # Give the current candidate a clear ON test, then advance.
                for _ in range(3):
                    radio.send(sender, encode(target, 7, seq, b"\x01\x01\x01\x01", key),
                               hold=args.hold)
                    seq += 1
                phase_index += 1
                phase_start = now
                frame_in_phase = 0
                command, param_tpl, target_hex = VARIANTS[names[phase_index]]
                command = int(command)
                target = bytes.fromhex(target_hex.replace(":", ""))
                params = bytes.fromhex(param_tpl.format(salt=salt.hex()))
                print(f"[phase] t={now - start:.0f}s variant={names[phase_index]} "
                      f"cmd={command} target={target.hex()} params={params.hex()}",
                      flush=True)

            radio.send(sender, encode(target, command, seq, params, PAIR_KEY),
                       hold=args.hold)
            seq += 1
            frame_in_phase += 1

            # Interleave an ON command so a successful bind is visible.
            if frame_in_phase % 5 == 0:
                radio.send(sender, encode(target, 7, seq, b"\x01\x01\x01\x01", key),
                           hold=args.hold)
                seq += 1
                print(f"  ON test t={time.time() - start:.0f}s variant={names[phase_index]} "
                      f"seq={seq - 1}", flush=True)
            if frame_in_phase % 20 == 0:
                state = plug_state(om)
                print(f"  status t={time.time() - start:.0f}s {state}", flush=True)

        # Final ON with the last candidate.
        for _ in range(4):
            radio.send(sender, encode(target, 7, seq, b"\x01\x01\x01\x01", key),
                       hold=args.hold)
            seq += 1
        print("[done] final ON frames sent", flush=True)
    finally:
        ad.StopDiscovery()
    return 0


if __name__ == "__main__":
    sys.exit(main())
