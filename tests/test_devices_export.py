"""Offline tests for portable plug-key exports.

Run with the project's normal Python:

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from plugbeacon.devices import DeviceStore


class KeyExportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="plugbeacon-export-")
        self.base = Path(self.temp.name)
        self.store = DeviceStore(str(self.base / "devices.json"))
        self.store.upsert("DC:23:4F:4E:BF:05", "Desk plug", b"a" * 16,
                          sequence=1)
        self.store.upsert("AA:BB:CC:DD:EE:FF", "Lamp", b"b" * 16, sequence=2)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_export_all_devices(self) -> None:
        target = self.base / "keys.json"
        count = self.store.export_file(str(target))
        package = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(count, 2)
        self.assertEqual(package["format"], "plugbeacon-keys")
        self.assertEqual({entry["name"] for entry in package["devices"]},
                         {"Desk plug", "Lamp"})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_export_only_selected_macs(self) -> None:
        target = self.base / "desk.json"
        count = self.store.export_file(target, macs=["dc234f4ebf05"])
        package = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(count, 1)
        self.assertEqual(package["devices"][0]["mac"], "dc234f4ebf05")

    def test_exported_subset_imports_elsewhere(self) -> None:
        target = self.base / "desk.json"
        self.store.export_file(target, macs=["DC:23:4F:4E:BF:05"])
        other = DeviceStore(str(self.base / "other" / "devices.json"))
        added, updated, skipped = other.import_file(str(target))
        self.assertEqual((added, updated, skipped), (1, 0, 0))
        self.assertIsNotNone(other.get("dc234f4ebf05"))
        self.assertIsNone(other.get("aabbccddeeff"))


if __name__ == "__main__":
    unittest.main()
