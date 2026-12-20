"""Offline tests for the optional Bluetooth Mesh integration.

Run with the project's normal Python (or a mesh virtual environment):

    python3 -m unittest discover -s tests -v

These tests never touch Bluetooth hardware. They exercise the mesh state
session, the private backup format, the one-time import from the standalone
mesh project, and the service-side JSON serialisation.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

try:
    from plugbeacon.mesh import session as mesh_session
    from plugbeacon.mesh.session import MeshError, MeshSession
    HAVE_MESH = True
except Exception as exc:  # pragma: no cover - depends on optional deps
    HAVE_MESH = False
    MESH_IMPORT_ERROR = exc


def _state(devices=None, *, netkey="00" * 16, appkey="11" * 16):
    return {
        "netkey": netkey,
        "appkey": appkey,
        "iv_index": 0,
        "netkey_index": 0,
        "appkey_index": 0,
        "provisioner_addr": 0x0001,
        "next_unicast": 0x0003,
        "seq": 7,
        "devices": devices or {},
    }


def _device(name="Test Bulb", key="22" * 16, uuid="33" * 16):
    return {
        "name": name,
        "device_key": key,
        "uuid": uuid,
        "address": "AA:BB:CC:DD:EE:FF",
        "bound_models": [0x1000, 0x1300, 0x1303, 0x1307],
        "last_level_pct": 40,
        "temperature": 2700,
        "mode": "temperature",
    }


def _package(devices, *, netkey="00" * 16, appkey="11" * 16):
    return {
        "format": "bulbctl-config",
        "version": 1,
        "kind": "mesh",
        "exported_at": "",
        "mesh": {
            "netkey": netkey,
            "appkey": appkey,
            "iv_index": 0,
            "netkey_index": 0,
            "appkey_index": 0,
            "provisioner_addr": 0x0001,
            "next_unicast": 0x0003,
            "seq": 7,
        },
        "devices": devices,
    }


def _write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o600)


@unittest.skipUnless(HAVE_MESH, f"mesh stack not importable: "
                     f"{globals().get('MESH_IMPORT_ERROR')}")
class MeshSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="plugbeacon-mesh-")
        self.base = Path(self.temp.name)
        self.state_path = self.base / "config" / "plugbeacon" / "mesh.json"
        _write_private(self.state_path, _state({"0x0002": _device()}))
        self.logs: list[str] = []
        self.session = MeshSession(self.state_path, log=self.logs.append)
        self.session.start()

    def tearDown(self) -> None:
        try:
            self.session.stop()
        finally:
            self.temp.cleanup()

    def test_devices_and_info(self) -> None:
        devices = self.session.devices()
        self.assertEqual([device["unicast"] for device in devices], [0x0002])
        self.assertEqual(devices[0]["name"], "Test Bulb")
        info = self.session.info()
        self.assertTrue(info["available"])
        self.assertTrue(info["started"])
        self.assertEqual(info["bulbs"], 1)
        self.assertEqual(info["controller"], 0x0001)
        self.assertFalse(info["connected"])

    def test_export_is_private_and_complete(self) -> None:
        target = self.base / "backup.json"
        result = self.session.export(target, kind="mesh")
        self.assertIn("exported whole mesh", result["summary"])
        package = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(package["kind"], "mesh")
        self.assertIn("0x0002", package["devices"])
        self.assertIn("netkey", package["mesh"])
        if os.name != "nt":
            mode = stat.S_IMODE(target.stat().st_mode)
            self.assertEqual(mode, 0o600)

    def test_export_one_bulb(self) -> None:
        target = self.base / "bulb.json"
        result = self.session.export(target, kind="bulb", unicast=0x0002)
        self.assertIn("bulb 'Test Bulb'", result["summary"])
        package = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(package["kind"], "bulb")
        self.assertEqual(list(package["devices"]), ["0x0002"])

    def test_import_merge_and_replace(self) -> None:
        backup = self.base / "backup.json"
        self.session.export(backup, kind="mesh")
        self.session.forget(0x0002)
        self.assertEqual(self.session.devices(), [])

        merged = self.session.import_package(backup)
        self.assertEqual(len(merged["devices"]), 1)
        self.assertIn("whole mesh", merged["summary"])

        replacement = self.base / "other.json"
        _write_private(replacement, _package(
            {"0x0005": _device(name="Other", key="44" * 16,
                               uuid="55" * 16)},
            netkey="66" * 16, appkey="77" * 16))
        replaced = self.session.import_package(replacement, replace=True)
        self.assertEqual([d["unicast"] for d in replaced["devices"]], [0x0005])
        self.assertEqual(replaced["devices"][0]["name"], "Other")
        self.assertIn("replaced", replaced["summary"])

    def test_forget(self) -> None:
        result = self.session.forget(0x0002)
        self.assertEqual(result["devices"], [])
        state = json.loads(self.state_path.read_text())
        self.assertEqual(state["devices"], {})

    def test_rename_updates_the_local_list_only(self) -> None:
        result = self.session.rename(0x0002, "  Desk lamp  ")
        self.assertEqual(result["name"], "Desk lamp")
        self.assertEqual([device["name"] for device in result["devices"]],
                         ["Desk lamp"])
        state = json.loads(self.state_path.read_text())
        self.assertEqual(state["devices"]["0x0002"]["name"], "Desk lamp")
        self.assertFalse(self.session.info()["connected"])
        with self.assertRaises(MeshError):
            self.session.rename(0x0002, "   ")

    def test_set_controller_changes_address_and_seq(self) -> None:
        result = self.session.set_controller("0x0100")
        self.assertIn("0x0100", result["summary"])
        self.assertEqual(result["mesh"]["controller"], 0x0100)
        self.assertEqual(self.session.info()["controller"], 0x0100)
        state = json.loads(self.state_path.read_text())
        self.assertEqual(state["provisioner_addr"], 0x0100)
        self.assertEqual(state["seq"], 7 + 10_000)
        self.assertEqual(state["devices"]["0x0002"]["name"], "Test Bulb")
        if os.name != "nt":
            mode = stat.S_IMODE(self.state_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

    def test_set_controller_same_address_is_a_noop(self) -> None:
        before = self.state_path.read_bytes()
        result = self.session.set_controller(0x0001)
        self.assertIn("already", result["summary"])
        self.assertEqual(result["mesh"]["controller"], 0x0001)
        self.assertEqual(self.state_path.read_bytes(), before)

    def test_set_controller_rejects_a_bulb_address(self) -> None:
        with self.assertRaises(MeshError) as caught:
            self.session.set_controller(0x0002)
        self.assertIn("already used by a bulb", str(caught.exception))
        state = json.loads(self.state_path.read_text())
        self.assertEqual(state["provisioner_addr"], 0x0001)
        self.assertEqual(state["seq"], 7)

    def test_set_controller_rejects_invalid_input(self) -> None:
        for value in ("nope", "0x8000", 0):
            with self.subTest(value=value):
                with self.assertRaises(MeshError):
                    self.session.set_controller(value)
        state = json.loads(self.state_path.read_text())
        self.assertEqual(state["provisioner_addr"], 0x0001)

    def test_log_does_not_leak_keys(self) -> None:
        joined = "\n".join(self.logs)
        self.assertNotIn("22" * 16, joined)
        self.assertNotIn("11" * 16, joined)
        self.assertNotIn("00" * 16, joined)


@unittest.skipUnless(HAVE_MESH, f"mesh stack not importable: "
                     f"{globals().get('MESH_IMPORT_ERROR')}")
class MeshApplyTests(unittest.TestCase):
    """Multi-bulb application without touching the radio."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="plugbeacon-mesh-")
        self.base = Path(self.temp.name)
        self.state_path = self.base / "config" / "plugbeacon" / "mesh.json"
        _write_private(self.state_path, _state({
            "0x0002": _device(),
            "0x0003": _device(name="Second", key="44" * 16,
                              uuid="55" * 16),
        }))
        self.logs: list[str] = []
        self.session = MeshSession(self.state_path, log=self.logs.append)
        self.session.start()
        self.calls: list[tuple] = []
        self.fail_for: set[int] = set()

        calls = self.calls
        fail_for = self.fail_for

        class FakeLink:
            def __init__(self, unicast):
                self.unicast = unicast

            async def set_power(self, on):
                calls.append((self.unicast, "power", bool(on)))

            async def set_level(self, pct):
                calls.append((self.unicast, "level", int(pct)))

            async def set_temperature(self, kelvin):
                calls.append((self.unicast, "temperature", int(kelvin)))

            async def set_colour(self, value):
                calls.append((self.unicast, "colour", str(value)))

            async def set_colour_hs(self, hue, saturation):
                calls.append((self.unicast, "hue_sat", (hue, saturation)))

            async def close(self):
                pass

        async def fake_link_for(unicast):
            if unicast in fail_for:
                raise RuntimeError("unreachable")
            return FakeLink(unicast)

        self.session._link_for = fake_link_for

    def tearDown(self) -> None:
        try:
            self.session.stop()
        finally:
            self.temp.cleanup()

    def test_all_bulbs_and_partial_failure(self) -> None:
        self.fail_for.add(0x0003)
        result = self.session.apply(["*"], "level", 20)
        self.assertEqual(result["applied"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual([item["unicast"] for item in result["results"]],
                         [0x0002, 0x0003])
        failed = [item for item in result["results"] if not item["ok"]]
        self.assertEqual(failed[0]["name"], "Second")
        self.assertIn("unreachable", failed[0]["error"])
        self.assertEqual(self.calls, [(0x0002, "level", 20)])

    def test_on_and_off_become_power_requests(self) -> None:
        self.assertEqual(self.session.apply(["0x0002"], "on")["applied"], 1)
        self.assertEqual(self.session.apply(["2"], "off")["applied"], 1)
        self.assertEqual(self.calls, [
            (0x0002, "power", True), (0x0002, "power", False)])

    def test_multi_step_applies_every_step_to_every_bulb(self) -> None:
        steps = [
            {"action": "level", "value": 30},
            {"action": "temperature", "value": 2700},
            {"action": "colour", "value": "#123456"},
        ]
        result = self.session.apply_steps(["*"], steps)
        self.assertEqual(result["applied"], 2)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(self.calls, [
            (0x0002, "level", 30),
            (0x0002, "temperature", 2700),
            (0x0002, "colour", "#123456"),
            (0x0003, "level", 30),
            (0x0003, "temperature", 2700),
            (0x0003, "colour", "#123456"),
        ])

    def test_multi_step_keeps_a_failed_bulb_out_of_the_rest(self) -> None:
        self.fail_for.add(0x0003)
        result = self.session.apply(["*"], "multi", [
            {"action": "on", "value": None},
            {"action": "level", "value": 45},
        ])
        self.assertEqual(result["applied"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.calls, [
            (0x0002, "power", True),
            (0x0002, "level", 45),
        ])

    def test_multi_step_rejects_unknown_or_invalid_steps(self) -> None:
        for steps in (
                [{"action": "sparkle", "value": 1}],
                [{"action": "level", "value": 101}],
                [{"action": "temperature", "value": 999}],
                [{"action": "colour", "value": "ff0000"}],
                [],
        ):
            with self.subTest(steps=steps):
                with self.assertRaises(MeshError):
                    self.session.apply_steps(["0x0002"], steps)
        self.assertEqual(self.calls, [])

    def test_unknown_bulb_is_reported_without_radio_work(self) -> None:
        with self.assertRaises(MeshError) as caught:
            self.session.apply(["0x0009"], "on")
        self.assertIn("not in the mesh", str(caught.exception))
        self.assertEqual(self.calls, [])

    def test_unknown_action_is_rejected(self) -> None:
        with self.assertRaises(MeshError):
            self.session.apply(["*"], "sparkle")
        self.assertEqual(self.calls, [])

    def test_empty_mesh_is_a_clear_error(self) -> None:
        self.session.forget(0x0002)
        self.session.forget(0x0003)
        with self.assertRaises(MeshError) as caught:
            self.session.apply(["*"], "on")
        self.assertIn("no bulbs", str(caught.exception))

    def test_provision_wraps_the_new_bulb(self) -> None:
        from unittest import mock

        async def fake_provision(state, uuid=None, name="Bulb",
                                 static_oob=None, log_fn=None):
            state.add_device(
                0x0004, name=name, uuid=uuid or "66" * 16,
                address="11:22:33:44:55:66", device_key=b"k" * 16,
                bound_models=[0x1000, 0x1300])
            return 0x0004

        with mock.patch.object(mesh_session._core(), "provision",
                               fake_provision):
            result = self.session.provision("New bulb", uuid="66" * 16)

        self.assertEqual(result["unicast"], 0x0004)
        self.assertEqual(result["name"], "New bulb")
        self.assertEqual(result["bound_models"], [0x1000, 0x1300])
        self.assertEqual(
            [device["unicast"] for device in result["devices"]],
            [0x0002, 0x0003, 0x0004])


@unittest.skipUnless(HAVE_MESH, f"mesh stack not importable: "
                     f"{globals().get('MESH_IMPORT_ERROR')}")
class MeshBrightnessPowerTests(unittest.TestCase):
    """Changing brightness must not change the lamp's on/off state."""

    def _link(self, calls):
        from types import SimpleNamespace

        from plugbeacon.mesh import core as mesh_core

        link = object.__new__(mesh_core.Link)
        link.unicast = 0x0002
        entry = {"last_level_pct": 40}
        link.state = SimpleNamespace(
            device=lambda _unicast: entry,
            save=lambda: calls.append(("save", entry.get("last_level_pct"))),
        )
        link.has = lambda model: model == mesh_core.MODEL_GENERIC_ONOFF_SERVER

        async def request(payload, opcode, **_kwargs):
            calls.append(("request", payload))
            return None

        async def apply_level(pct):
            calls.append(("level", pct))

        link.request = request
        link._apply_level = apply_level
        return link

    def test_zero_turns_off_without_changing_the_level(self) -> None:
        calls: list[tuple] = []
        import asyncio
        asyncio.run(self._link(calls).set_level(0))
        self.assertEqual([call[0] for call in calls],
                         ["request", "save"])
        payload = calls[0][1]
        self.assertEqual(payload[-2], 0)
        self.assertEqual(calls[1][1], 0)

    def test_positive_level_sets_brightness_without_turning_on(self) -> None:
        calls: list[tuple] = []
        import asyncio
        asyncio.run(self._link(calls).set_level(20))
        self.assertEqual([call[0] for call in calls],
                         ["level", "save"])
        self.assertEqual(calls[0][1], 20)

    def test_temperature_change_does_not_send_onoff(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from plugbeacon.mesh import core as mesh_core

        calls: list[tuple] = []
        link = object.__new__(mesh_core.Link)
        link.unicast = 0x0002
        entry = {"last_level_pct": 40, "temperature": 2700}
        link.state = SimpleNamespace(
            device=lambda _unicast: entry,
            save=lambda: calls.append(("save", entry.get("temperature"))),
        )
        link.has = lambda model: model == mesh_core.MODEL_LIGHT_CTL_SERVER

        async def request(payload, opcode, **_kwargs):
            calls.append(("request", payload))
            return None

        async def ensure_lightness_range():
            return (0, 0xFFFF)

        link.request = request
        link.ensure_lightness_range = ensure_lightness_range
        asyncio.run(link.set_temperature(3000))
        self.assertEqual([call[0] for call in calls], ["request", "save"])
        self.assertEqual(entry["temperature"], 3000)

    def test_colour_change_does_not_send_onoff(self) -> None:
        import asyncio
        from types import SimpleNamespace
        from plugbeacon.mesh import core as mesh_core

        calls: list[tuple] = []
        link = object.__new__(mesh_core.Link)
        link.unicast = 0x0002
        entry = {"last_level_pct": 40, "mode": "colour"}
        link.state = SimpleNamespace(
            device=lambda _unicast: entry,
            save=lambda: calls.append(("save", entry.get("hue"))),
        )
        link.has = lambda model: model == mesh_core.MODEL_LIGHT_HSL_SERVER

        async def request(payload, opcode, **_kwargs):
            calls.append(("request", payload))
            return SimpleNamespace(params=b"")

        async def ensure_lightness_range():
            return (0, 0xFFFF)

        link.request = request
        link.ensure_lightness_range = ensure_lightness_range
        asyncio.run(link.set_colour_hs(120, 80))
        self.assertEqual([call[0] for call in calls], ["request", "save"])
        self.assertEqual((entry["hue"], entry["saturation"]), (120, 80))


@unittest.skipUnless(HAVE_MESH, f"mesh stack not importable: "
                     f"{globals().get('MESH_IMPORT_ERROR')}")
class MeshImportAndLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="plugbeacon-mesh-")
        self.base = Path(self.temp.name)
        self.old_env = {
            name: os.environ.get(name)
            for name in ("PLUGBEACON_MESH_LEGACY", "PLUGBEACON_MESH_STATE")
        }

    def tearDown(self) -> None:
        for name, value in self.old_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        self.temp.cleanup()

    def test_legacy_state_is_imported_once(self) -> None:
        legacy = self.base / "bulbctl" / "state.json"
        target = self.base / "plugbeacon" / "mesh.json"
        _write_private(legacy, _state({"0x0002": _device()}))
        os.environ["PLUGBEACON_MESH_LEGACY"] = str(legacy)

        logs: list[str] = []
        session = MeshSession(target, log=logs.append)
        try:
            session.start()
            self.assertEqual(len(session.devices()), 1)
            self.assertTrue(target.is_file())
            self.assertIn("imported existing mesh", "\n".join(logs))
            if os.name != "nt":
                self.assertEqual(
                    stat.S_IMODE(target.stat().st_mode), 0o600)
        finally:
            session.stop()

        # A second start must not overwrite the copied file.
        before = target.read_bytes()
        again = MeshSession(target, log=logs.append)
        try:
            again.start()
            self.assertEqual(target.read_bytes(), before)
        finally:
            again.stop()

    def test_second_owner_is_rejected(self) -> None:
        target = self.base / "mesh.json"
        _write_private(target, _state({"0x0002": _device()}))
        first = MeshSession(target)
        second = MeshSession(target)
        first.start()
        try:
            with self.assertRaises(MeshError) as caught:
                second.start()
            self.assertIn("already using", str(caught.exception))
        finally:
            try:
                second.stop()
            finally:
                first.stop()

    def test_status_plain_converts_tuples(self) -> None:
        plain = mesh_session._plain(
            {"range": (1, 50), "nested": {"temp": (2000, 6500)},
             "name": "Bulb"})
        self.assertEqual(plain, {
            "range": [1, 50],
            "nested": {"temp": [2000, 6500]},
            "name": "Bulb",
        })


class ServiceRadioGuardTests(unittest.TestCase):
    """Tuya sends must not run into an open mesh proxy connection."""

    def setUp(self) -> None:
        from plugbeacon import service

        self.service = service
        self.temp = tempfile.TemporaryDirectory(prefix="plugbeacon-service-")
        self.base = Path(self.temp.name)

        class Transport:
            name = "test radio"
            can_send = True

            def __init__(self):
                self.sent = []

            def send(self, frame, hold=0.4):
                self.sent.append((frame, hold))

        self.transport = Transport()
        self.hub = service.Hub(
            self.transport,
            store_path=str(self.base / "devices.json"),
            schedule_path=str(self.base / "schedules.json"))
        self.logs: list[str] = []
        self.hub.log = self.logs.append

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_unicast_accepts_json_forms(self) -> None:
        self.assertEqual(self.service._unicast(2), 2)
        self.assertEqual(self.service._unicast("2"), 2)
        self.assertEqual(self.service._unicast("0x0002"), 2)
        for bad in (0, 0x8000, None, "nope"):
            with self.assertRaises(ValueError):
                self.service._unicast(bad)

    def test_send_proceeds_when_no_mesh_session(self) -> None:
        self.hub.send_raw(b"\x01", 0.1)
        self.assertEqual(self.transport.sent, [(b"\x01", 0.1)])

    def test_send_releases_a_connected_mesh_link_first(self) -> None:
        class Mesh:
            connected = True

            def info(self):
                return {"connected": self.connected}

            def release(self):
                self.connected = False

        mesh = Mesh()
        self.hub._mesh = mesh
        self.hub.send_raw(b"\x02", 0.2)
        self.assertFalse(mesh.connected)
        self.assertEqual(self.transport.sent, [(b"\x02", 0.2)])
        self.assertTrue(any("released" in line for line in self.logs))

    def test_send_is_refused_if_the_mesh_link_stays_open(self) -> None:
        class BusyMesh:
            def info(self):
                return {"connected": True}

            def release(self):
                raise RuntimeError("mesh operation in progress")

        self.hub._mesh = BusyMesh()
        with self.assertRaises(self.service.TransportError):
            self.hub.send_raw(b"\x03", 0.1)
        self.assertEqual(self.transport.sent, [])
        self.assertTrue(any("could not release" in line for line in self.logs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
