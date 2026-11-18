"""Offline tests for the schedule file format and its mesh extensions."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from plugbeacon.schedules import (
    Schedule,
    ScheduleStore,
    describe_targets,
    format_days,
    parse_unicast,
)


class VersionOneCompatibilityTests(unittest.TestCase):
    """A schedules.json written by an older PlugBeacon must still load."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="plugbeacon-sched-")
        self.path = Path(self.temp.name) / "schedules.json"
        self.path.write_text(json.dumps({
            "format": "plugbeacon-schedules",
            "version": 1,
            "schedules": [{
                "id": "abcdef123456",
                "name": "Morning",
                "enabled": True,
                "action": "on",
                "time": "07:00",
                "days": [0, 1, 2, 3, 4],
                "targets": ["DC:23:4F:4E:BF:05"],
                "repeats": 6,
                "hold": 0.4,
                "grace_minutes": 30,
            }],
        }), encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_loads_as_a_plug_schedule(self) -> None:
        store = ScheduleStore(str(self.path))
        [schedule] = store.all()
        self.assertEqual(schedule.kind, "plug")
        self.assertEqual(schedule.action, "on")
        self.assertIsNone(schedule.value)
        self.assertEqual(schedule.plug_value, 1)
        self.assertEqual(schedule.targets, ["DC:23:4F:4E:BF:05"])
        self.assertEqual(schedule.describe_action(), "ON")
        self.assertEqual(schedule.value_text(), "")

    def test_rewriting_upgrades_the_version(self) -> None:
        store = ScheduleStore(str(self.path))
        store.save()
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 2)
        self.assertEqual(data["schedules"][0]["kind"], "plug")
        if os.name != "nt":
            mode = stat.S_IMODE(self.path.stat().st_mode)
            self.assertEqual(mode, 0o600)


class MeshScheduleTests(unittest.TestCase):
    def test_level_round_trip(self) -> None:
        schedule = Schedule(
            name="Evening dim", kind="mesh", action="level", value="20",
            at="20:00", days=[0, 1, 2, 3, 4, 5, 6],
            targets=["0x0002", "2", "0x0003"])
        self.assertEqual(schedule.value, 20)
        self.assertEqual(schedule.targets, ["0x0002", "0x0002", "0x0003"])
        self.assertEqual(schedule.describe_action(), "20%")
        self.assertEqual(schedule.value_text(), "20")
        restored = Schedule.from_json(schedule.to_json())
        self.assertEqual(restored.kind, "mesh")
        self.assertEqual(restored.action, "level")
        self.assertEqual(restored.value, 20)
        self.assertEqual(restored.targets, schedule.targets)

    def test_all_bulbs_target_is_kept(self) -> None:
        schedule = Schedule(
            name="All", kind="mesh", action="on", at="18:00",
            days=[0], targets=["*"])
        self.assertEqual(schedule.targets, ["*"])
        self.assertEqual(schedule.describe_action(), "ON")
        self.assertEqual(describe_targets(schedule.targets), "all")
        mixed = Schedule(
            name="All", kind="mesh", action="on", at="18:00",
            days=[0], targets=["*", "0x0002"])
        self.assertEqual(mixed.targets, ["*"])

    def test_temperature_and_colour_round_trip(self) -> None:
        warm = Schedule(
            name="Warm", kind="mesh", action="temperature", value=2700,
            at="19:00", days=[1], targets=["0x0002"])
        self.assertEqual(warm.describe_action(), "2700 K")
        colour = Schedule(
            name="Red", kind="mesh", action="colour", value="#FF0000",
            at="21:00", days=[2], targets=["0x0002"])
        self.assertEqual(colour.value, "#ff0000")
        self.assertEqual(colour.describe_action(), "#ff0000")
        self.assertEqual(Schedule.from_json(colour.to_json()).value,
                         "#ff0000")

    def test_validation_rejects_bad_values(self) -> None:
        cases = [
            dict(action="level", value=101),
            dict(action="level", value=-1),
            dict(action="level", value="bright"),
            dict(action="temperature", value=999),
            dict(action="temperature", value=10001),
            dict(action="colour", value="ff0000"),
            dict(action="colour", value="#ff00"),
            dict(action="power", value=None),
            dict(action="on", value=None,
                 targets=["0x0000"]),
            dict(action="on", value=None, targets=["nope"]),
        ]
        for index, change in enumerate(cases):
            change.setdefault("action", "on")
            with self.subTest(index=index, change=change):
                with self.assertRaises(ValueError):
                    Schedule(name="Bad", kind="mesh", at="12:00", days=[0],
                             **change)

    def test_plug_schedules_still_reject_mesh_actions(self) -> None:
        with self.assertRaises(ValueError):
            Schedule(name="Bad", kind="plug", action="level", value=20,
                     at="12:00", days=[0])
        with self.assertRaises(ValueError):
            Schedule(name="Bad", kind="other", action="on",
                     at="12:00", days=[0])

    def test_parse_unicast_accepts_both_spellings(self) -> None:
        self.assertEqual(parse_unicast("0x0002"), 2)
        self.assertEqual(parse_unicast("2"), 2)
        self.assertEqual(parse_unicast("0x7fff"), 0x7FFF)
        for bad in ("", "0x0000", "0x8000", "0x10000", "zzz"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_unicast(bad)

    def test_format_days(self) -> None:
        self.assertEqual(format_days(range(7)), "daily")
        self.assertEqual(format_days(range(5)), "weekdays")
        self.assertEqual(format_days([5, 6]), "weekends")
        self.assertEqual(format_days([0, 3]), "Mon, Thu")


if __name__ == "__main__":
    unittest.main()
