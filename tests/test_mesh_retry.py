"""Offline tests for per-bulb retries of scheduled mesh actions."""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from plugbeacon.mesh_retry import MeshRetryManager
from plugbeacon.service import Hub


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _failed(unicasts, error="bulb is offline"):
    return {"results": [
        {"unicast": unicast, "name": f"0x{unicast:04x}", "ok": False,
         "error": error}
        for unicast in unicasts]}


def _succeeded(unicasts):
    return {"results": [
        {"unicast": unicast, "name": f"0x{unicast:04x}", "ok": True,
         "error": ""}
        for unicast in unicasts]}


class RetryManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _FakeClock()
        self.calls: list[tuple] = []
        self.releases: list[str] = []
        self.outcome = _failed
        self.manager = MeshRetryManager(
            self._apply, release=self._release, log=lambda _m: None,
            interval=60.0, clock=self.clock, autostart=False)

    def _apply(self, unicasts, action, value, source, guards):
        self.calls.append((list(unicasts), action, value, source, guards))
        return self.outcome(unicasts)

    def _release(self, reason):
        self.releases.append(reason)

    def _trigger(self, unicasts, action="level", value=20,
                 source="schedule “Evening”"):
        guards, moment = self.manager.begin_trigger(
            unicasts, now=self.clock())
        self.manager.finish_trigger(
            guards, action, value, source, moment,
            result=self.outcome(unicasts))
        return guards

    def test_failure_retries_every_minute_until_success(self) -> None:
        self._trigger([2])
        self.assertEqual(self.manager.pending()[2][:2], ("level", 20))
        self.assertEqual(self.manager.run_due(1059.9), 0)
        self.assertEqual(self.calls, [])

        self.clock.now = 1060.0
        self.assertEqual(self.manager.run_due(), 1)
        self.assertEqual(self.calls[0][0], [2])
        self.assertEqual(self.calls[0][3], "schedule “Evening” (retry)")
        self.assertEqual(self.manager.pending()[2][2], 1120.0)
        self.assertEqual(self.releases, ["a mesh retry run"])

        self.outcome = _succeeded
        self.clock.now = 1120.0
        self.assertEqual(self.manager.run_due(), 1)
        self.assertEqual(self.manager.pending(), {})
        self.assertEqual(self.releases, ["a mesh retry run"] * 2)

    def test_successful_initial_run_queues_no_retry(self) -> None:
        self.outcome = _succeeded
        self._trigger([2])
        self.assertEqual(self.manager.pending(), {})
        self.assertEqual(self.manager.run_due(9999.0), 0)

    def test_new_trigger_restarts_the_cadence(self) -> None:
        self._trigger([2])                       # due 1060
        self.clock.now = 1030.0
        self._trigger([2], action="power", value=True)
        self.assertEqual(self.manager.pending()[2][2], 1090.0)
        self.assertEqual(self.manager.run_due(1060.0), 0)
        self.assertEqual(self.calls, [])
        self.clock.now = 1090.0
        self.assertEqual(self.manager.run_due(), 1)
        self.assertEqual(self.calls[0][1:3], ("power", True))

    def test_new_trigger_for_another_schedule_still_replaces(self) -> None:
        self._trigger([2], value=20, source="schedule “Dim”")
        self.clock.now = 1015.0
        self._trigger([2], action="on", value=None,
                      source="schedule “All on”")
        self.clock.now = 1060.0
        self.assertEqual(self.manager.run_due(), 0)
        self.assertEqual(self.manager.pending()[2][:2], ("on", None))
        self.clock.now = 1075.0
        self.assertEqual(self.manager.run_due(), 1)
        self.assertEqual(self.calls[0][3], "schedule “All on” (retry)")

    def test_other_bulbs_keep_their_retry(self) -> None:
        self._trigger([2, 3])
        self.assertEqual(sorted(self.manager.pending()), [2, 3])
        self.clock.now = 1030.0
        self._trigger([2], action="off", value=None)
        self.assertEqual(sorted(self.manager.pending()), [2, 3])
        self.clock.now = 1060.0
        self.outcome = _succeeded
        self.assertEqual(self.manager.run_due(), 1)
        self.assertEqual(self.calls[0][0], [3])
        self.assertEqual(sorted(self.manager.pending()), [2])

    def test_failures_are_grouped_by_action_value_and_source(self) -> None:
        self._trigger([2], action="level", value=20,
                      source="schedule “Dim”")
        self.clock.now = 1005.0
        self._trigger([3], action="on", value=None,
                      source="schedule “All on”")
        self.outcome = _succeeded
        self.clock.now = 1100.0
        self.assertEqual(self.manager.run_due(), 2)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.manager.pending(), {})

    def test_snapshot_reports_due_time_attempts_and_error(self) -> None:
        self._trigger([2], source="schedule “Dim”")
        snapshot = self.manager.snapshot()
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(snapshot[0]["unicast"], 2)
        self.assertEqual(snapshot[0]["action"], "level")
        self.assertEqual(snapshot[0]["value"], 20)
        self.assertEqual(snapshot[0]["source"], "schedule “Dim”")
        self.assertEqual(snapshot[0]["due_in"], 60.0)
        self.assertEqual(snapshot[0]["attempts"], 1)
        self.assertEqual(snapshot[0]["error"], "bulb is offline")

        self.clock.now = 1060.0
        self.manager.run_due()
        snapshot = self.manager.snapshot()
        self.assertEqual(snapshot[0]["attempts"], 2)
        self.assertEqual(snapshot[0]["due_in"], 60.0)

    def test_snapshot_is_sorted_by_due_time(self) -> None:
        self.clock.now = 1000.0
        self._trigger([3])
        self.clock.now = 1005.0
        self._trigger([2])
        self.assertEqual([item["unicast"] for item in
                          self.manager.snapshot()], [3, 2])

    def test_cancel_returns_how_many_were_removed(self) -> None:
        self._trigger([2, 3])
        self.assertEqual(self.manager.cancel([2]), 1)
        self.assertEqual(self.manager.cancel([2]), 0)
        self.assertEqual(self.manager.cancel_all(), 1)
        self.assertEqual(self.manager.cancel_all(), 0)

    def test_cancel_drops_only_the_named_bulb(self) -> None:
        self._trigger([2, 3])
        self.manager.cancel([2])
        self.assertEqual(sorted(self.manager.pending()), [3])
        self.clock.now = 1060.0
        self.outcome = _succeeded
        self.assertEqual(self.manager.run_due(), 1)
        self.assertEqual(self.calls[0][0], [3])

    def test_cancel_all_drops_every_retry(self) -> None:
        self._trigger([2, 3])
        self.manager.cancel_all()
        self.assertEqual(self.manager.pending(), {})
        self.assertEqual(self.manager.run_due(9999.0), 0)

    def test_skipped_result_forgets_the_retry(self) -> None:
        self._trigger([2])
        self.manager.complete(
            list(self.manager._entries.values()),
            {"results": [], "skipped": True}, now=1060.0)
        self.assertEqual(self.manager.pending(), {})

    def test_global_failure_keeps_the_retry_with_its_error(self) -> None:
        self._trigger([2])
        self.manager.complete(
            list(self.manager._entries.values()), None,
            error="no proxy advert seen", now=1060.0)
        self.assertEqual(self.manager.pending()[2][2], 1120.0)

    def test_current_ignores_stale_generations(self) -> None:
        guards, _moment = self.manager.begin_trigger([2, 3])
        self.manager.begin_trigger([2])
        self.assertEqual(self.manager.current(guards), [3])
        self.assertEqual(self.manager.current({}), [])

    def test_trigger_skips_missed_cadence_ticks(self) -> None:
        guards, moment = self.manager.begin_trigger([2], now=1000.0)
        self.clock.now = 1195.0
        self.manager.finish_trigger(
            guards, "level", 20, "schedule “Late”", moment,
            result=_failed([2]))
        self.assertEqual(self.manager.pending()[2][2], 1240.0)

    def test_worker_thread_runs_due_retries(self) -> None:
        ran = threading.Event()
        calls: list[tuple] = []

        def apply(unicasts, action, value, source, guards):
            calls.append((list(unicasts), action, value, source))
            ran.set()
            return _succeeded(unicasts)

        manager = MeshRetryManager(apply, interval=0.01, autostart=True)
        manager.start()
        try:
            guards, moment = manager.begin_trigger([2])
            manager.finish_trigger(
                guards, "level", 20, "schedule “Fast”", moment,
                result=_failed([2]))
            self.assertTrue(ran.wait(2.0))
        finally:
            manager.stop()
        self.assertEqual(
            calls, [([2], "level", 20, "schedule “Fast” (retry)")])
        self.assertEqual(manager.pending(), {})


class _FakeMesh:
    def __init__(self) -> None:
        self.devices_list = [
            {"unicast": 0x0002, "name": "Bulb 1"},
            {"unicast": 0x0003, "name": "Bulb 2"},
        ]
        self.calls: list[tuple] = []
        self.results: dict[int, bool] = {}
        self.error: Exception | None = None

    def devices(self):
        return list(self.devices_list)

    def info(self):
        return {"started": True, "available": True, "bulbs": len(
            self.devices_list)}

    def apply(self, targets, action, value=None):
        self.calls.append((list(targets), action, value))
        if self.error is not None:
            raise self.error
        items = [str(item) for item in targets]
        if "*" in items:
            items = [f"0x{item['unicast']:04x}"
                     for item in self.devices_list]
        results = []
        for text in items:
            unicast = int(str(text), 16)
            ok = self.results.get(unicast, True)
            results.append({
                "unicast": unicast, "name": f"0x{unicast:04x}", "ok": ok,
                "error": "" if ok else "bulb is offline",
            })
        return {"applied": sum(1 for item in results if item["ok"]),
                "results": results}

    def forget(self, unicast):
        self.devices_list = [item for item in self.devices_list
                             if item["unicast"] != unicast]
        return {"forgotten": unicast}

    def import_package(self, path, replace=False):
        return {"imported": 1, "replace": bool(replace)}


class HubRetryIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="plugbeacon-retry-")
        base = Path(self.temp.name)
        self.hub = Hub(
            _FakeTransport(),
            store_path=str(base / "config" / "devices.json"),
            schedule_path=str(base / "config" / "schedules.json"),
        )
        self.logs: list[str] = []
        self.hub.log = self.logs.append
        self.mesh = _FakeMesh()
        self.hub.mesh = lambda: self.mesh
        self.clock = _FakeClock()
        self.releases: list[str] = []
        self.hub.release_mesh_link = lambda reason="": (
            self.releases.append(reason) or True)
        self.hub._mesh_retries = MeshRetryManager(
            self.hub._run_mesh_retry,
            release=lambda reason: self.hub.release_mesh_link(reason),
            log=lambda message: self.hub.log(message),
            interval=60.0, clock=self.clock, autostart=False)

    def tearDown(self) -> None:
        self.hub._mesh_retries.stop(timeout=1.0)
        self.temp.cleanup()

    def test_resolve_targets_expands_star_and_skips_unknown(self) -> None:
        self.assertEqual(self.hub._resolve_mesh_targets(["*"]), [2, 3])
        self.assertEqual(
            self.hub._resolve_mesh_targets(["0x0003", "2"]), [3, 2])
        self.assertEqual(
            self.hub._resolve_mesh_targets(["0x00ff", "nonsense"]), [])

    def test_failed_bulb_is_retried_after_a_minute(self) -> None:
        self.mesh.results = {2: False}
        self.hub.mesh_apply_scheduled(
            ["*"], "level", 20, source="schedule “Evening”")
        self.assertEqual(self.mesh.calls, [(["*"], "level", 20)])
        pending = self.hub._mesh_retries.pending()
        self.assertEqual(sorted(pending), [2])
        self.assertEqual(pending[2][2], 1060.0)
        self.assertTrue(any("Bulb" in line or "0x0002" in line
                            for line in self.logs))
        self.assertTrue(any("will retry 0x0002 once a minute" in line
                            for line in self.logs))

        self.clock.now = 1060.0
        self.mesh.results = {2: True}
        self.assertEqual(self.hub._mesh_retries.run_due(), 1)
        self.assertEqual(self.mesh.calls[-1], (["0x0002"], "level", 20))
        self.assertEqual(self.hub._mesh_retries.pending(), {})
        self.assertEqual(self.releases, ["a mesh retry run"])

    def test_successful_bulbs_get_no_retry(self) -> None:
        self.mesh.results = {2: True, 3: True}
        self.hub.mesh_apply_scheduled(["*"], "on", None,
                                      source="schedule “All on”")
        self.assertEqual(self.hub._mesh_retries.pending(), {})

    def test_multi_step_retry_keeps_every_step(self) -> None:
        steps = [
            {"action": "level", "value": 20},
            {"action": "temperature", "value": 2700},
        ]
        self.mesh.results = {2: False}
        self.hub.mesh_apply_scheduled(
            ["*"], "multi", steps, source="schedule “Combo”")
        self.assertEqual(self.mesh.calls, [(["*"], "multi", steps)])
        pending = self.hub._mesh_retries.pending()
        self.assertEqual(pending[2][:2], ("multi", steps))
        reply = self.hub.mesh_retries()
        self.assertEqual(reply["retries"][0]["action_text"],
                         "20% + 2700 K")

        self.clock.now = 1060.0
        self.mesh.results = {2: True}
        self.assertEqual(self.hub._mesh_retries.run_due(), 1)
        self.assertEqual(self.mesh.calls[-1], (["0x0002"], "multi", steps))
        self.assertEqual(self.hub._mesh_retries.pending(), {})

    def test_initial_failure_still_queues_retries(self) -> None:
        self.mesh.error = RuntimeError("no proxy advert seen")
        with self.assertRaises(RuntimeError):
            self.hub.mesh_apply_scheduled(["*"], "on", None,
                                          source="schedule “All on”")
        self.assertEqual(sorted(self.hub._mesh_retries.pending()), [2, 3])

    def test_new_trigger_overrides_an_in_flight_retry(self) -> None:
        guards, moment = self.hub._mesh_retries.begin_trigger([2], now=1000.0)
        self.hub._mesh_retries.finish_trigger(
            guards, "level", 20, "schedule “Dim”", moment,
            result={"results": [
                {"unicast": 2, "name": "Bulb 1", "ok": False,
                 "error": "bulb is offline"}]})

        entered = threading.Event()
        gate = threading.Event()
        results: list[dict] = []

        class _Gate:
            def __enter__(self):
                entered.set()
                gate.wait(2.0)

            def __exit__(self, *_exc):
                return False

        self.hub.send_lock = _Gate()

        def retry():
            results.append(self.hub.mesh_apply_guarded(
                [2], "level", 20, "schedule “Dim” (retry)", guards))

        worker = threading.Thread(target=retry, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(2.0))

        # A newer trigger arrives while the retry is waiting for the radio.
        self.hub._mesh_retries.begin_trigger([2], now=1060.0)
        gate.set()
        worker.join(2.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results, [{"applied": 0, "results": [],
                                    "skipped": True}])
        self.assertEqual(self.mesh.calls, [])

    def test_forget_cancels_retries_for_that_bulb(self) -> None:
        self.mesh.results = {2: False, 3: False}
        self.hub.mesh_apply_scheduled(["*"], "off", None,
                                      source="schedule “Night”")
        self.assertEqual(sorted(self.hub._mesh_retries.pending()), [2, 3])
        self.hub.mesh_forget(0x0002)
        self.assertEqual(sorted(self.hub._mesh_retries.pending()), [3])

    def test_replace_import_cancels_all_retries(self) -> None:
        self.mesh.results = {2: False, 3: False}
        self.hub.mesh_apply_scheduled(["*"], "off", None,
                                      source="schedule “Night”")
        self.hub.mesh_import("backup.json", replace=True)
        self.assertEqual(self.hub._mesh_retries.pending(), {})

    def test_merge_import_keeps_pending_retries(self) -> None:
        self.mesh.results = {2: False}
        self.hub.mesh_apply_scheduled(["0x0002"], "off", None,
                                      source="schedule “Night”")
        self.hub.mesh_import("backup.json", replace=False)
        self.assertEqual(sorted(self.hub._mesh_retries.pending()), [2])

    def test_list_pending_retries_includes_names_and_text(self) -> None:
        self.mesh.results = {2: False}
        self.hub.mesh_apply_scheduled(["*"], "level", 20,
                                      source="schedule “Dim”")
        reply = self.hub.mesh_retries()
        self.assertEqual(reply["count"], 1)
        item = reply["retries"][0]
        self.assertEqual(item["unicast"], 2)
        self.assertEqual(item["target"], "0x0002")
        self.assertEqual(item["name"], "Bulb 1")
        self.assertEqual(item["action_text"], "20%")
        self.assertEqual(item["attempts"], 1)
        self.assertEqual(item["error"], "bulb is offline")
        self.assertAlmostEqual(item["due_in"], 60.0, places=1)
        self.assertTrue(item["next_at"])

    def test_cancel_one_pending_retry(self) -> None:
        self.mesh.results = {2: False, 3: False}
        self.hub.mesh_apply_scheduled(["*"], "off", None,
                                      source="schedule “Night”")
        reply = self.hub.mesh_retry_cancel(0x0002)
        self.assertEqual(reply["cancelled"], 1)
        self.assertEqual(reply["count"], 1)
        self.assertEqual([item["unicast"] for item in reply["retries"]], [3])
        self.assertTrue(
            any("cancelled 1 pending mesh retry" in line
                for line in self.logs))

    def test_cancel_every_pending_retry(self) -> None:
        self.mesh.results = {2: False, 3: False}
        self.hub.mesh_apply_scheduled(["*"], "off", None,
                                      source="schedule “Night”")
        reply = self.hub.mesh_retry_cancel()
        self.assertEqual(reply["cancelled"], 2)
        self.assertEqual(reply["count"], 0)
        self.assertEqual(reply["retries"], [])
        self.assertTrue(
            any("cancelled 2 pending mesh retries" in line
                for line in self.logs))


class _FakeTransport:
    name = "fake radio"

    def available(self):
        return True, "fake radio"

    def close(self):
        pass


if __name__ == "__main__":
    unittest.main()
