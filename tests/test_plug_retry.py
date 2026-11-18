"""Offline tests for per-plug retries of scheduled Tuya actions."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from plugbeacon.mesh_retry import RetryManager
from plugbeacon.service import Hub

MAC = "DC:23:4F:4E:BF:05"
PLUG_ID = "dc234f4ebf05"


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeTransport:
    name = "fake radio"

    def available(self):
        return True, "fake radio"

    def close(self):
        pass


class HubPlugRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="plugbeacon-plug-retry-")
        base = Path(self.temp.name)
        self.hub = Hub(
            _FakeTransport(),
            store_path=str(base / "config" / "devices.json"),
            schedule_path=str(base / "config" / "schedules.json"),
        )
        self.logs: list[str] = []
        self.hub.log = self.logs.append
        self.hub.fresh_store().upsert(
            MAC, "Desk plug", b"k" * 16, sequence=1)
        self.clock = _FakeClock()
        self.calls: list[tuple] = []
        self.should_fail = True
        self.hub.switch = self._switch
        self.hub._plug_retries = RetryManager(
            self.hub._run_plug_retry,
            log=lambda message: self.hub.log(message),
            interval=60.0, clock=self.clock, autostart=False,
            name="test-plug-retry",
        )

    def tearDown(self) -> None:
        self.hub._plug_retries.stop(timeout=1.0)
        self.temp.cleanup()

    def _switch(self, macs, value, repeats=6, hold=0.4, source="request"):
        self.calls.append((list(macs), value, repeats, hold, source))
        if self.should_fail:
            raise RuntimeError("adapter busy")
        return {"macs": list(macs), "value": value}

    def test_failed_plug_schedule_is_retried_after_a_minute(self) -> None:
        with self.assertRaises(RuntimeError):
            self.hub.switch_scheduled(
                [MAC], 1, repeats=3, hold=0.2,
                source="schedule “Morning”")
        pending = self.hub._plug_retries.pending()
        self.assertEqual(list(pending), [PLUG_ID])
        self.assertEqual(pending[PLUG_ID][2], 1060.0)
        self.assertTrue(any("will retry DC:23:4F:4E:BF:05" in line
                            for line in self.logs))

        self.clock.now = 1060.0
        self.should_fail = False
        self.assertEqual(self.hub._plug_retries.run_due(), 1)
        self.assertEqual(self.calls[-1], (
            [PLUG_ID], 1, 3, 0.2,
            "schedule “Morning” (retry)"))
        self.assertEqual(self.hub._plug_retries.pending(), {})

    def test_successful_plug_run_queues_no_retry(self) -> None:
        self.should_fail = False
        self.hub.switch_scheduled([MAC], 0, source="schedule “Night”")
        self.assertEqual(self.hub._plug_retries.pending(), {})

    def test_new_trigger_replaces_the_pending_plug_retry(self) -> None:
        with self.assertRaises(RuntimeError):
            self.hub.switch_scheduled([MAC], 1,
                                      source="schedule “Morning”")
        self.clock.now = 1030.0
        with self.assertRaises(RuntimeError):
            self.hub.switch_scheduled([MAC], 0,
                                      source="schedule “Night”")
        pending = self.hub._plug_retries.pending()
        self.assertEqual(pending[PLUG_ID][:2], ("off", 0))
        self.assertEqual(pending[PLUG_ID][2], 1090.0)

    def test_combined_retry_list_includes_plug_details(self) -> None:
        with self.assertRaises(RuntimeError):
            self.hub.switch_scheduled([MAC], 1,
                                      source="schedule “Morning”")
        reply = self.hub.scheduled_retries()
        self.assertEqual(reply["count"], 1)
        item = reply["retries"][0]
        self.assertEqual(item["kind"], "plug")
        self.assertEqual(item["target"], MAC)
        self.assertEqual(item["name"], "Desk plug")
        self.assertEqual(item["action_text"], "ON")
        self.assertEqual(item["attempts"], 1)
        self.assertEqual(item["error"], "adapter busy")
        self.assertAlmostEqual(item["due_in"], 60.0, places=1)
        self.assertTrue(item["next_at"])

    def test_cancel_one_pending_plug_retry(self) -> None:
        with self.assertRaises(RuntimeError):
            self.hub.switch_scheduled([MAC], 1,
                                      source="schedule “Morning”")
        reply = self.hub.retry_cancel("plug", MAC)
        self.assertEqual(reply["cancelled"], 1)
        self.assertEqual(reply["count"], 0)
        self.assertTrue(
            any("cancelled 1 pending scheduled retry" in line
                for line in self.logs))

    def test_unknown_plug_target_does_not_queue_anything(self) -> None:
        with self.assertRaises(Exception):
            self.hub.switch_scheduled(
                ["AA:BB:CC:DD:EE:FF"], 1,
                source="schedule “Missing”")
        self.assertEqual(self.hub._plug_retries.pending(), {})


if __name__ == "__main__":
    unittest.main()
