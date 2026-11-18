#!/usr/bin/env python3
"""Bind a virtual remote to a Tuya Beacon plug, then send on/off.

Usage:
  python3 tools/bind_test.py --sender c2:00:00:00:00:01 --salt 6172 --seconds 20

The plug must be in pairing mode (fast blink) while the binding frames run.
"""
import argparse
import sys
from pathlib import Path
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from plugbeacon import radio  # noqa: E402
from plugbeacon.beacon import PAIR_KEY, encode, xxtea  # noqa: E402
from plugbeacon.bluez import TARGET  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sender", default="c2:00:00:00:00:01")
    ap.add_argument("--salt", default="6172")
    ap.add_argument("--seconds", type=float, default=20.0)
    ap.add_argument("--seq", type=int, default=20000)
    ap.add_argument("--hold", type=float, default=0.7)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    sender = bytes.fromhex(args.sender.replace(":", ""))
    salt = bytes.fromhex(args.salt)
    if sender[0] & 0xC0 != 0xC0:
        ap.error("sender must be a static random address (first byte 0xC0-0xFF)")
    key = xxtea(salt + sender[2:6] + b"TuyaIoT-OS", PAIR_KEY)
    print(f"sender={sender.hex(':')} salt={salt.hex()} derived_key={key.hex()}", flush=True)

    if not radio.available():
        print("error: native/beacon-send helper is missing or not executable", flush=True)
        return 2

    if args.dry_run:
        frame = encode(TARGET, 7, args.seq, b"\x01\x01\x01\x00", key)
        print("dry-run frame:", frame.hex(), flush=True)
        radio.send(sender, frame, hold=args.hold)
        print("dry-run OK", flush=True)
        return 0

    # 1. Binding frames: command 8, params 03 00 01 <salt> 00000000
    count = max(1, int(args.seconds / args.hold))
    print(f"broadcasting {count} binding frames over ~{args.seconds:.0f}s", flush=True)
    print(">>> Put the plug in pairing mode now (hold its button until rapid blink).", flush=True)
    bind_params = b"\x03\x00\x01" + salt + b"\x00" * 4
    for i in range(count):
        seq = args.seq + i
        frame = encode(TARGET, 8, seq, bind_params, PAIR_KEY)
        try:
            radio.send(sender, frame, hold=args.hold)
        except Exception as exc:
            print(f"  bind frame {i} failed: {exc}", flush=True)
            return 1
        if i % 10 == 0:
            print(f"  bind {i}/{count} seq={seq}", flush=True)

    # 2. ON / OFF test frames
    base = args.seq + count + 20
    print("sending ON frames", flush=True)
    for i in range(3):
        frame = encode(TARGET, 7, base + i, b"\x01\x01\x01\x01", key)
        radio.send(sender, frame, hold=args.hold)
    print("pausing 3s", flush=True)
    time.sleep(3)
    print("sending OFF frames", flush=True)
    for i in range(3):
        frame = encode(TARGET, 7, base + 5 + i, b"\x01\x01\x01\x00", key)
        radio.send(sender, frame, hold=args.hold)

    print("done", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
