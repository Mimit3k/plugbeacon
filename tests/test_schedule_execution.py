"""Offline tests for dispatching schedules from the background service."""
from __future__ import annotations

import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from plugbeacon.schedules import Schedule, ScheduleStore, local_zone
from plugbeacon.service import Hub


class _FakeTransport:
    name = "fake radio"

    def available(self):
        return True, "fake radio"

    def close(self):
        pass


class SchedulerDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="plugbeacon-sched-")
        base = Path(self.temp.name)
        self.hub = Hub(
            _FakeTransport(),
            store_path=str(base / "config" / "devices.json"),
            schedule_path=str(base / "config" / "schedules.json"),
        )
        self.logs: list[str] = []
        self.hub.log = self.logs.append
        self.mesh_calls: list[tuple] = []
        self.switch_calls: list[tuple] = []
        self.done = threading.Event()

        def mesh_apply_scheduled(targets, action, value=None,
                                 source="schedule"):
            self.mesh_calls.append((list(targets), action, value, source))
            self.done.set()
            return {"applied": 1, "failed": 0, "results": []}

        def switch(targets, value, repeats=6, hold=0.4, source=""):
            self.switch_calls.append((list(targets), value, source))
            return {"macs": list(targets), "names": [], "value": value}

        self.hub.mesh_apply_scheduled = mesh_apply_scheduled
        self.hub.switch = switch
        self.hub.fresh_store().upsert(
            "DC:23:4F:4E:BF:05", "Desk plug", b"k" * 16, sequence=1)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _due(self, schedule: Schedule) -> None:
        store = self.hub.schedule_store
        store.upsert(schedule)
        self.hub.scheduler._mtime = store.mtime()
        self.hub.scheduler._reset(reload=False)
        with self.hub.scheduler._lock:
            self.hub.scheduler._next[schedule.id] = (
                datetime.now(local_zone()) - timedelta(seconds=2))

    def test_mesh_schedule_is_dispatched_on_a_worker(self) -> None:
        schedule = Schedule(
            name="Evening dim", kind="mesh", action="level", value=20,
            at="20:00", days=list(range(7)), targets=["0x0002"])
        self._due(schedule)
        self.hub.scheduler._tick()
        self.assertTrue(self.done.wait(2.0))
        self.assertEqual(self.mesh_calls, [
            (["0x0002"], "level", 20, "schedule “Evening dim”")])
        self.assertEqual(self.switch_calls, [])

    def test_multi_step_mesh_schedule_is_dispatched(self) -> None:
        steps = [
            {"action": "level", "value": 20},
            {"action": "temperature", "value": 2700},
            {"action": "colour", "value": "#ff0000"},
        ]
        schedule = Schedule(
            name="Combo", kind="mesh", action="level", value=20,
            steps=steps, at="20:00", days=list(range(7)),
            targets=["0x0002"])
        self._due(schedule)
        self.hub.scheduler._tick()
        self.assertTrue(self.done.wait(2.0))
        self.assertEqual(self.mesh_calls, [
            (["0x0002"], "multi", steps, "schedule “Combo”")])
        self.assertEqual(self.switch_calls, [])

    def test_mesh_run_releases_the_link_when_done(self) -> None:
        released = threading.Event()
        reasons = []

        def release(reason="Tuya transmission"):
            reasons.append(reason)
            released.set()
            return True

        self.hub.release_mesh_link = release
        schedule = Schedule(
            name="Evening dim", kind="mesh", action="level", value=20,
            at="20:00", days=list(range(7)), targets=["0x0002"])
        self._due(schedule)
        self.hub.scheduler._tick()
        self.assertTrue(self.done.wait(2.0))
        self.assertTrue(released.wait(2.0))
        self.assertEqual(reasons, ["a scheduled mesh run"])

    def test_all_bulbs_target_is_passed_through(self) -> None:
        schedule = Schedule(
            name="All on", kind="mesh", action="on", at="18:00",
            days=[0], targets=["*"])
        self._due(schedule)
        self.hub.scheduler._tick()
        self.assertTrue(self.done.wait(2.0))
        self.assertEqual(self.mesh_calls[0][:3], (["*"], "on", None))

    def test_plug_schedule_still_uses_the_tuya_path(self) -> None:
        schedule = Schedule(
            name="Morning", kind="plug", action="on", at="07:00",
            days=[0], targets=["DC:23:4F:4E:BF:05"])
        self._due(schedule)
        self.hub.scheduler._tick()
        self.assertEqual(self.switch_calls, [(
            ["dc234f4ebf05"], 1, "schedule “Morning”")])
        self.assertEqual(self.mesh_calls, [])

    def test_mesh_failure_is_recorded_without_killing_the_tick(self) -> None:
        failed = threading.Event()
        released = threading.Event()

        def broken(targets, action, value=None, source="schedule"):
            raise RuntimeError("proxy is unreachable")

        def note(*_args, **_kwargs):
            failed.set()

        self.hub.mesh_apply_scheduled = broken
        self.hub.release_mesh_link = lambda reason="": released.set()
        self.hub.log = lambda message: (self.logs.append(message), note())
        schedule = Schedule(
            name="Broken", kind="mesh", action="off", at="20:00",
            days=[0], targets=["0x0002"])
        self._due(schedule)
        self.hub.scheduler._tick()
        self.assertTrue(failed.wait(2.0))
        self.assertTrue(released.wait(2.0))
        self.assertEqual(self.hub.last_error, "proxy is unreachable")

    def test_late_mesh_run_is_skipped_by_the_grace_window(self) -> None:
        schedule = Schedule(
            name="Too late", kind="mesh", action="on", at="20:00",
            days=[0], targets=["*"], grace_minutes=5)
        store = self.hub.schedule_store
        store.upsert(schedule)
        self.hub.scheduler._mtime = store.mtime()
        self.hub.scheduler._reset(reload=False)
        with self.hub.scheduler._lock:
            self.hub.scheduler._next[schedule.id] = (
                datetime.now(local_zone()) - timedelta(minutes=20))
        self.hub.scheduler._tick()
        self.assertFalse(self.done.wait(0.3))
        self.assertEqual(self.mesh_calls, [])
        self.assertTrue(any("skipped" in line for line in self.logs))

    def test_disabled_mesh_schedule_does_not_run(self) -> None:
        schedule = Schedule(
            name="Off duty", kind="mesh", action="on", at="20:00",
            days=[0], targets=["*"], enabled=False)
        store = self.hub.schedule_store
        store.upsert(schedule)
        self.hub.scheduler._mtime = store.mtime()
        self.hub.scheduler._reset(reload=False)
        self.hub.scheduler._tick()
        self.assertFalse(self.done.wait(0.3))
        self.assertEqual(self.mesh_calls, [])

    def test_reload_keeps_a_due_rule(self) -> None:
        schedule = Schedule(
            name="Due", kind="mesh", action="level", value=30,
            at="20:00", days=[0], targets=["*"])
        store = self.hub.schedule_store
        store.upsert(schedule)
        self.hub.scheduler._mtime = store.mtime()
        self.hub.scheduler._reset(reload=False)
        due = datetime.now(local_zone()) - timedelta(seconds=5)
        with self.hub.scheduler._lock:
            self.hub.scheduler._next[schedule.id] = due
        # Saving an unrelated change bumps the mtime; the due rule must stay.
        store.set_enabled(schedule.id, True)
        self.hub.scheduler._reload_if_changed()
        with self.hub.scheduler._lock:
            self.assertEqual(self.hub.scheduler._next.get(schedule.id), due)
        self.hub.scheduler._tick()
        self.assertTrue(self.done.wait(2.0))


if __name__ == "__main__":
    unittest.main()
