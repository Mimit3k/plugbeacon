"""Command-line control for a Tuya Beacon smart plug.

The plug accepts broadcast Tuya Beacon download-DP frames.  A fresh or reset
plug uses the SDK's built-in pairing key; `provision` replaces that with a
random per-device key stored on this computer.

Usage:
    ./plug provision   # once, while the plug is blinking
    ./plug on
    ./plug off
    ./plug status
"""
import argparse
import json
import os
import secrets
import sys
import time

import dbus

from plugbeacon import paths, radio
from plugbeacon.beacon import PAIR_KEY, crc, encode

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

PLUG_ADDRESS = "DC:23:4F:4E:BF:05"
TARGET = bytes.fromhex("ffffffffffff")  # broadcast
SENDER = bytes.fromhex("c20000000001")  # advertising address used on air
DP_ONOFF = 0x01
DP_BOOL = 0x01
DP_LEN = 0x01

_state_override = paths.env("STATE")
STATE_PATH = (_state_override if _state_override is not None
              else paths.state_path("state.json"))
_key_override = paths.env("KEY")
KEY_PATH = (_key_override if _key_override is not None
            else os.path.join(os.path.dirname(STATE_PATH), "key"))
PENDING_PATH = KEY_PATH + ".pending"
SN_MASK = 0xFFFFFF


# ---------------------------------------------------------------- state file

def load_sequence():
    """Return the next sequence number, persisted across runs."""
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as handle:
            saved = int(json.load(handle).get("sequence", 0))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        saved = 0
    # A time-derived floor keeps the counter increasing even if state is lost.
    floor = int(time.time()) & SN_MASK
    sequence = max(saved, floor) & SN_MASK
    return sequence or 1


def save_sequence(sequence):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    temporary = f"{STATE_PATH}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump({"sequence": sequence & SN_MASK}, handle)
        handle.write("\n")
    os.replace(temporary, STATE_PATH)


def read_key(path):
    """Return a stored 16-byte key, or None if unavailable/invalid."""
    try:
        with open(path, "r", encoding="ascii") as handle:
            text = handle.read().strip()
        key = bytes.fromhex(text)
    except (OSError, ValueError):
        return None
    return key if len(key) == 16 else None


def write_secret(path, key):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(key.hex() + "\n")
    os.chmod(path, 0o600)


def active_key():
    return read_key(KEY_PATH) or PAIR_KEY


# ---------------------------------------------------------------- BLE access

def _adapter():
    bus = dbus.SystemBus()
    om = dbus.Interface(bus.get_object(BLUEZ, "/"), OM_IFACE)
    path = next(
        str(p) for p, interfaces in om.GetManagedObjects().items()
        if ADAPTER_IFACE in interfaces
    )
    adapter = dbus.Interface(bus.get_object(BLUEZ, path), ADAPTER_IFACE)
    props = dbus.Interface(bus.get_object(BLUEZ, path), PROPS_IFACE)
    props.Set(ADAPTER_IFACE, "Powered", dbus.Boolean(True))
    try:
        adapter.SetDiscoveryFilter({
            "Transport": dbus.String("le"),
            "DuplicateData": dbus.Boolean(True),
            "RSSI": dbus.Int16(-100),
        })
    except dbus.DBusException:
        pass
    return om, adapter


def _plug_data(om):
    """Latest (manufacturer data, RSSI) advertised by the plug, or None."""
    for interfaces in om.GetManagedObjects().values():
        device = interfaces.get("org.bluez.Device1")
        if not device or str(device.get("Address", "")) != PLUG_ADDRESS:
            continue
        for company, value in (device.get("ManufacturerData") or {}).items():
            if int(company) != 0xD007:
                continue
            return bytes(bytearray(value)), int(device.get("RSSI", 0))
    return None


def scan(status=None, timeout=20.0):
    """Scan until the plug reports `status` (or any status)."""
    om, adapter = _adapter()
    try:
        adapter.StartDiscovery()
    except dbus.DBusException:
        pass
    try:
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = _plug_data(om)
            if found and (status is None or found[0][0] == status):
                return found
            time.sleep(0.2)
        return None
    finally:
        try:
            adapter.StopDiscovery()
        except dbus.DBusException:
            pass


def print_status():
    found = scan(timeout=20.0)
    if found is None:
        print(f"plug {PLUG_ADDRESS}: not seen")
        return 1
    data, rssi = found
    status = data[0]
    if status == 0x01:
        label = "pairing (LED blinking)"
    elif status == 0x04:
        label = "ready"
    else:
        label = "unknown"
    print(f"plug {PLUG_ADDRESS}: {label} (status 0x{status:02x}, rssi {rssi} dBm)")
    if read_key(KEY_PATH):
        print("local key: personalised")
    else:
        print("local key: default (not provisioned)")
    return 0


# ---------------------------------------------------------------- commands

def send_power(value, repeats, hold):
    if not radio.available():
        raise SystemExit(radio.missing_helper_message())
    if value not in (0, 1):
        raise ValueError("power value must be 0 or 1")

    key = active_key()
    params = bytes([DP_ONOFF, DP_BOOL, DP_LEN, value])
    sequence = load_sequence()
    save_sequence(sequence + repeats)
    label = "personalised" if key != PAIR_KEY else "default"
    print(f"key: {label}", flush=True)
    for index in range(repeats):
        frame = encode(TARGET, 7, sequence + index, params, key)
        radio.send(SENDER, frame, hold=hold)
        print(f"sent {'ON' if value else 'OFF'} {index + 1}/{repeats}", flush=True)


def provision(wait_timeout, verify_timeout, repeats, hold):
    if not radio.available():
        raise SystemExit(radio.missing_helper_message())
    if read_key(KEY_PATH):
        print("note: replacing the existing personalised key")

    print(
        "\nPut the plug into pairing mode:\n"
        "  hold its power button for 5-10 seconds until the LED blinks.\n"
        "  If that does nothing, power it on for ~3 seconds and off for\n"
        "  ~1 second, five times in a row, then leave it on.\n",
        flush=True,
    )
    print(f"waiting up to {wait_timeout:.0f}s for the plug to report status 01 ...",
          flush=True)
    found = scan(status=0x01, timeout=wait_timeout)
    if found is None:
        print("error: never saw the pairing blink; nothing was changed", flush=True)
        return 1
    print(f"pairing blink seen (rssi {found[1]} dBm)", flush=True)

    key = secrets.token_bytes(16)
    # The device key changes after each half: the second frame is decrypted
    # with (first 9 bytes of new key) + (last 7 bytes of the old key).
    hybrid = key[:9] + PAIR_KEY[9:]
    first = encode(TARGET, 2, 0, key[:9], PAIR_KEY)
    second = encode(
        TARGET, 2, 1,
        key[9:] + b"\x00" + bytes([crc(key)]),
        hybrid,
    )
    write_secret(PENDING_PATH, key)

    print(f"sending key half 1/2 ({repeats} frames)", flush=True)
    for _ in range(repeats):
        radio.send(SENDER, first, hold=hold)
    print(f"sending key half 2/2 ({repeats} frames)", flush=True)
    for _ in range(repeats):
        radio.send(SENDER, second, hold=hold)

    print(f"waiting up to {verify_timeout:.0f}s for the plug's acknowledgement ...",
          flush=True)
    acknowledged = scan(status=0x04, timeout=verify_timeout)
    if acknowledged is None:
        print(
            "error: no acknowledgement. The plug may have missed a frame.\n"
            f"The candidate key was kept at {PENDING_PATH}.\n"
            "Power-cycle it and run `./plug provision` again.",
            flush=True,
        )
        return 2

    os.replace(PENDING_PATH, KEY_PATH)
    os.chmod(KEY_PATH, 0o600)
    print(f"provisioned (key fingerprint {key[:4].hex()}...)", flush=True)
    print("the plug now uses the personalised key", flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Control a Tuya Beacon smart plug")
    parser.add_argument("--repeats", type=int, default=6,
                        help="frames per command (default 6)")
    parser.add_argument("--hold", type=float, default=0.4,
                        help="seconds to advertise each frame (default 0.4)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("on", help="switch the plug on")
    sub.add_parser("off", help="switch the plug off")
    sub.add_parser("status", help="scan and report the plug state")
    pairing = sub.add_parser(
        "provision", help="store a random per-device key in the plug")
    pairing.add_argument("--wait", type=float, default=180.0,
                         help="seconds to wait for the pairing blink (default 180)")
    pairing.add_argument("--verify", type=float, default=20.0,
                         help="seconds to wait for the acknowledgement (default 20)")
    args = parser.parse_args()

    if args.command == "status":
        return print_status()

    if args.command == "provision":
        try:
            return provision(args.wait, args.verify, args.repeats, args.hold)
        except RuntimeError as error:
            print(f"error: {error}", file=sys.stderr)
            return 1

    try:
        send_power(1 if args.command == "on" else 0, args.repeats, args.hold)
    except RuntimeError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"plug should now be {args.command.upper()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
