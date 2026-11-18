"""Persistent registry of known Tuya Beacon devices.

The registry stores each device's MAC, display name, 16-byte key and the next
sequence number.  It also implements the portable key export/import format used
to move devices between computers:

    {
      "format": "plugbeacon-keys",
      "version": 1,
      "exported": "2026-11-08T12:00:00Z",
      "devices": [
        {"mac": "dc234f4ebf05", "name": "Desk plug",
         "key": "00112233445566778899aabbccddeeff", "sequence": 123456}
      ]
    }
"""
from __future__ import annotations

import contextlib
import json
import os
import time
from dataclasses import dataclass

from plugbeacon import paths

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

SN_MASK = 0xFFFFFF
FORMAT = "plugbeacon-keys"


def default_config_path() -> str:
    return paths.config_path("devices.json")


def legacy_key_path() -> str:
    override = paths.env("KEY")
    if override:
        return override
    return paths.state_path("key")


def normalize_mac(value: str) -> str:
    mac = value.replace(":", "").replace("-", "").replace(" ", "").lower()
    if len(mac) != 12:
        raise ValueError(f"invalid MAC address: {value!r}")
    int(mac, 16)
    return mac


def format_mac(mac: str) -> str:
    return ":".join(mac[i:i + 2] for i in range(0, 12, 2)).upper()


def time_sequence() -> int:
    """A large, time-derived sequence that avoids the device's SN history."""
    return (int(time.time() * 10) & SN_MASK) or 1


@contextlib.contextmanager
def _registry_lock(path: str):
    """Serialize registry read-modify-write across processes."""
    lock_path = path + ".lock"
    directory = os.path.dirname(lock_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":  # pragma: no cover - Windows
            import msvcrt
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
        elif fcntl is not None:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":  # pragma: no cover - Windows
                import msvcrt
                os.lseek(descriptor, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            elif fcntl is not None:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _secure_write(path: str | os.PathLike[str], text: str) -> None:
    path = os.fspath(path)
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temporary = path + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, path)


@dataclass
class Device:
    mac: str
    name: str
    key: bytes
    sequence: int = 0

    @property
    def display_mac(self) -> str:
        return format_mac(self.mac)

    def to_json(self) -> dict:
        return {
            "mac": self.mac,
            "name": self.name,
            "key": self.key.hex(),
            "sequence": self.sequence & SN_MASK,
        }

    @classmethod
    def from_json(cls, data: dict) -> "Device":
        mac = normalize_mac(str(data["mac"]))
        name = str(data.get("name") or format_mac(mac))
        key = bytes.fromhex(str(data["key"]).strip())
        if len(key) != 16:
            raise ValueError("device key must be 16 bytes")
        sequence = int(data.get("sequence") or 0) & SN_MASK
        return cls(mac=mac, name=name, key=key, sequence=sequence)


class DeviceStore:
    def __init__(self, path: str | None = None):
        self.path = path or default_config_path()
        # Legacy migration is only meaningful for the real registry, never
        # for a temporary or test store at an explicit path.
        self._migrate = path is None
        self.devices: dict[str, Device] = {}
        self.load()
        if self._migrate:
            self._migrate_legacy_key()

    # -- persistence -----------------------------------------------------
    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            self.devices = {}
            return
        except (OSError, ValueError, json.JSONDecodeError):
            # Keep the last good in-memory copy if the file is temporarily
            # unreadable or being replaced.
            return
        entries = data.get("devices", []) if isinstance(data, dict) else data
        devices = {}
        for entry in entries or []:
            try:
                device = Device.from_json(entry)
            except (KeyError, TypeError, ValueError):
                continue
            devices[device.mac] = device
        self.devices = devices

    def save(self) -> None:
        payload = {
            "format": FORMAT,
            "version": 1,
            "devices": [device.to_json()
                        for device in sorted(self.devices.values(),
                                             key=lambda d: d.name.lower())],
        }
        _secure_write(self.path, json.dumps(payload, indent=2) + "\n")

    def _migrate_legacy_key(self) -> None:
        """Import the single-device key written by the original CLI."""
        with _registry_lock(self.path):
            self.load()
            if self.devices or os.path.exists(self.path):
                return
            try:
                with open(legacy_key_path(), "r", encoding="ascii") as handle:
                    key = bytes.fromhex(handle.read().strip())
            except (OSError, ValueError):
                return
            if len(key) != 16:
                return
            # The CLI was written for this specific plug; keep the migration
            # narrowly scoped and let the user rename it in the GUI.
            mac = "dc234f4ebf05"
            self.devices[mac] = Device(mac=mac, name="Beacon plug",
                                       key=key, sequence=time_sequence())
            self.save()

    # -- lookups ---------------------------------------------------------
    def get(self, mac: str) -> Device | None:
        try:
            return self.devices.get(normalize_mac(mac))
        except ValueError:
            return None

    def upsert(self, mac: str, name: str, key: bytes,
               sequence: int | None = None) -> Device:
        mac = normalize_mac(mac)
        if len(key) != 16:
            raise ValueError("device key must be 16 bytes")
        with _registry_lock(self.path):
            self.load()
            device = self.devices.get(mac)
            if device is None:
                device = Device(mac=mac, name=name or format_mac(mac), key=key,
                                sequence=time_sequence() if sequence is None
                                else sequence & SN_MASK)
                self.devices[mac] = device
            else:
                device.name = name or device.name
                device.key = key
                if sequence is not None:
                    device.sequence = sequence & SN_MASK
            self.save()
        return device

    def remove(self, mac: str) -> bool:
        mac = normalize_mac(mac)
        with _registry_lock(self.path):
            self.load()
            if mac not in self.devices:
                return False
            del self.devices[mac]
            self.save()
        return True

    def reserve_sequence(self, mac: str, count: int = 1) -> int:
        """Return a base sequence for `count` frames and persist the next one."""
        mac = normalize_mac(mac)
        with _registry_lock(self.path):
            # Reload under the lock so a send in another process (the
            # service, or the GUI) cannot reuse an old sequence.
            self.load()
            device = self.devices.get(mac)
            if device is None:
                raise KeyError(mac)
            base = max(device.sequence, time_sequence()) & SN_MASK
            device.sequence = (base + count) & SN_MASK
            self.save()
        return base

    # -- portable export / import ---------------------------------------
    def export_file(self, path: str | os.PathLike[str], macs=None) -> int:
        """Write the registry (or only ``macs``) to a portable key file."""
        selected = None
        if macs is not None:
            selected = {normalize_mac(mac) for mac in macs}
        devices = [device for device in sorted(
            self.devices.values(), key=lambda d: d.name.lower())
            if selected is None or device.mac in selected]
        payload = {
            "format": FORMAT,
            "version": 1,
            "exported": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "devices": [device.to_json() for device in devices],
        }
        _secure_write(path, json.dumps(payload, indent=2) + "\n")
        return len(payload["devices"])

    def import_file(self, path: str, overwrite: bool = True) -> tuple[int, int, int]:
        """Merge devices from an export file.

        Returns (added, updated, skipped).
        """
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        entries = data.get("devices", []) if isinstance(data, dict) else data
        if not isinstance(entries, list):
            raise ValueError("not a PlugBeacon key file")
        added = updated = skipped = 0
        with _registry_lock(self.path):
            self.load()
            for entry in entries:
                try:
                    other = Device.from_json(entry)
                except (KeyError, TypeError, ValueError):
                    skipped += 1
                    continue
                current = self.devices.get(other.mac)
                if current is not None and not overwrite:
                    skipped += 1
                    continue
                if current is None:
                    added += 1
                else:
                    updated += 1
                # Keep the local sequence if it is further ahead.
                sequence = other.sequence if current is None else max(
                    current.sequence, other.sequence)
                self.devices[other.mac] = Device(
                    mac=other.mac, name=other.name, key=other.key,
                    sequence=sequence)
            self.save()
        return added, updated, skipped
