"""Offline tests for the optional LAN web interface."""
from __future__ import annotations

import http.client
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from plugbeacon import webui
from plugbeacon.schedules import Schedule, ScheduleStore

PASSWORD = "correct horse battery"
MAC = "dc234f4ebf05"


class _Device:
    def __init__(self, mac: str, name: str):
        self.mac = mac
        self.name = name


class _Store:
    def __init__(self, devices):
        self.devices = {device.mac: device for device in devices}


class _Mesh:
    def __init__(self):
        self.calls = []
        self.devices_calls = 0

    def devices(self):
        self.devices_calls += 1
        return [{
            "unicast": 2,
            "name": "Bulb 1",
            "address": "F0:D1:B8:1D:65:3B",
            "uuid": "",
            "models": [0x1303, 0x1307],
            "has_colour": True,
            "has_temperature": True,
            "hue": 20,
            "saturation": 80,
            "temperature": 2700,
            "mode": "colour",
            "last_level_pct": 60,
        }]

    def control(self, unicast, action, value):
        self.calls.append((unicast, action, value))
        status = {
            "unicast": unicast,
            "name": "Bulb 1",
            "on": True,
            "level_pct": 60,
            "temperature": 2700,
            "hue": 20,
            "saturation": 80,
            "mode": "temperature",
        }
        if action == "level":
            status["level_pct"] = int(value)
        if action == "power":
            status["on"] = bool(value)
        return status

    def status(self, unicast):
        return {
            "unicast": unicast,
            "name": "Bulb 1",
            "on": False,
            "level_pct": 35,
            "temperature": 3000,
            "temperature_range": [2200, 4000],
            "mode": "temperature",
        }


class _Scheduler:
    def next_runs(self):
        return {}


class _Hub:
    def __init__(self, root: str):
        self.transport = SimpleNamespace(name="fake radio", can_send=True)
        self.radio_ok = True
        self.radio_message = ""
        self.started = time.time()
        self.send_lock = threading.RLock()
        self.devices = [_Device(MAC, "Desk lamp")]
        self.mesh_calls = []
        self.switch_calls = []
        self.cancelled = []
        self.released = []
        self.last_sent = {}
        self.schedule_store = ScheduleStore(
            os.path.join(root, "schedules.json"))
        self.scheduler = _Scheduler()
        self._mesh = _Mesh()

    def fresh_store(self):
        return _Store(self.devices)

    def mesh_info(self):
        return {"bulbs": 1, "connected": False, "error": "",
                "available": True}

    def mesh(self):
        return self._mesh

    def switch(self, targets, value, source="request"):
        self.switch_calls.append((list(targets), int(value), source))
        macs = list(targets)
        if "*" in macs:
            macs = [device.mac for device in self.devices]
        self.last_sent = {"macs": macs, "value": int(value),
                          "time": time.time()}
        return {
            "macs": macs,
            "names": ["Desk lamp"],
            "repeats": 6,
            "value": int(value),
        }

    def scheduled_retries(self):
        return {
            "count": 1,
            "retries": [{
                "kind": "plug",
                "name": "Desk lamp",
                "target": "DC:23:4F:4E:BF:05",
                "action": "on",
                "action_text": "ON",
                "due_in": 42.0,
                "next_at": "12:00:42",
                "attempts": 2,
                "error": "radio busy",
                "source": "schedule “Evening”",
            }],
        }

    def retry_cancel(self, kind=None, target=None):
        self.cancelled.append((kind, target))
        return {"cancelled": 1, "retries": [], "count": 0}

    def release_mesh_link(self, reason="Tuya transmission"):
        self.released.append((reason, time.time()))
        return True

    def log(self, _message):
        pass


class _Client:
    def __init__(self, port: int):
        self.port = port
        self.cookie = ""

    def request(self, method: str, path: str, body=None,
                headers: dict | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port,
                                                timeout=10)
        payload = None
        merged = {"X-Requested-With": "PlugBeacon"}
        if body is not None:
            payload = json.dumps(body).encode()
            merged["Content-Type"] = "application/json"
        if self.cookie:
            merged["Cookie"] = self.cookie
        merged.update(headers or {})
        try:
            connection.request(method, path, body=payload, headers=merged)
            response = connection.getresponse()
            raw = response.read()
            cookie = response.getheader("Set-Cookie") or ""
            if cookie:
                self.cookie = cookie.split(";", 1)[0]
            try:
                data = json.loads(raw) if raw else {}
            except ValueError:
                data = {"_text": raw.decode("utf-8", "replace")}
            return response.status, data
        finally:
            connection.close()

    def login(self, password: str = PASSWORD):
        return self.request("POST", "/api/login", {"password": password})


class WebConfigTests(unittest.TestCase):
    def test_config_roundtrip_and_permissions(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "web.json")
            config = webui.load_config(path)
            self.assertFalse(config["enabled"])
            self.assertEqual(config["port"], webui.DEFAULT_PORT)
            config["enabled"] = True
            webui.save_config(config, path)
            loaded = webui.load_config(path)
            self.assertTrue(loaded["enabled"])
            self.assertEqual(loaded["password_hash"], "")
            webui.set_password(config, PASSWORD)
            webui.save_config(config, path)
            loaded = webui.load_config(path)
            self.assertTrue(loaded["enabled"])
            self.assertTrue(webui.verify_password(
                loaded["password_hash"], PASSWORD))
            self.assertFalse(webui.verify_password(
                loaded["password_hash"], "wrong"))
            if os.name != "nt":
                mode = stat.S_IMODE(os.stat(path).st_mode)
                self.assertEqual(mode, 0o600)

    def test_bad_config_falls_back(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "web.json")
            Path(path).write_text("{ not json", encoding="utf-8")
            config = webui.load_config(path)
            self.assertFalse(config["enabled"])
            self.assertEqual(config["bind"], webui.DEFAULT_BIND)

    def test_any_password_length_and_clearing(self):
        config = {}
        webui.set_password(config, "x")
        self.assertTrue(webui.verify_password(config["password_hash"], "x"))
        # Setting a password clears the session secret, invalidating sessions.
        self.assertEqual(config["secret"], "")

        webui.set_password(config, PASSWORD)
        self.assertTrue(webui.verify_password(
            config["password_hash"], PASSWORD))
        self.assertEqual(config["secret"], "")

        # Passwords are not trimmed: leading and trailing spaces are part of
        # the secret, exactly as typed in the GUI and the login page.
        webui.set_password(config, "  spaced  ")
        self.assertTrue(webui.verify_password(
            config["password_hash"], "  spaced  "))
        self.assertFalse(webui.verify_password(
            config["password_hash"], "spaced"))

        webui.set_password(config, "")
        self.assertEqual(config["password_hash"], "")
        self.assertEqual(config["secret"], "")

    def test_enabled_without_password_roundtrips(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "web.json")
            config = webui.load_config(path)
            config["enabled"] = True
            webui.save_config(config, path)
            loaded = webui.load_config(path)
            self.assertTrue(loaded["enabled"])
            self.assertFalse(loaded["password_hash"])
            if os.name != "nt":
                mode = stat.S_IMODE(os.stat(path).st_mode)
                self.assertEqual(mode, 0o600)

    def test_urls_follow_bind(self):
        self.assertEqual(
            webui.describe_urls({"bind": "127.0.0.1", "port": 9000}),
            ["http://127.0.0.1:9000"])
        self.assertEqual(
            webui.describe_urls({"bind": "::1", "port": 9000}),
            ["http://[::1]:9000"])

    def test_session_expiry_and_tamper(self):
        token = webui.issue_session("secret", now=1000.0)
        self.assertTrue(webui.check_session("secret", token, now=1001.0))
        self.assertFalse(webui.check_session(
            "secret", token,
            now=1000.0 + webui.SESSION_SECONDS + 1))
        self.assertFalse(webui.check_session("other", token, now=1001.0))
        self.assertFalse(webui.check_session("secret", token + "0",
                                             now=1001.0))


class WebServerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.hub = _Hub(self.directory.name)
        config = webui.load_config(os.path.join(self.directory.name,
                                                "web.json"))
        webui.set_password(config, PASSWORD)
        config["secret"] = "test-secret"
        config["enabled"] = True
        self.server = webui.WebServer(
            self.hub, config, host="127.0.0.1", port=0).start()
        self.client = _Client(self.server.port)

    def tearDown(self):
        self.server.stop()
        self.directory.cleanup()

    # -- auth ---------------------------------------------------------
    def test_login_page_and_unauthenticated_api(self):
        status, data = self.client.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Sign in", data["_text"])
        status, data = self.client.request("GET", "/api/state")
        self.assertEqual(status, 401)
        self.assertIn("error", data)

    def test_wrong_password_and_rate_limit(self):
        status, _data = self.client.login("nope")
        self.assertEqual(status, 401)
        for _ in range(webui.LOGIN_LIMIT):
            self.client.login("nope")
        status, data = self.client.login()
        self.assertEqual(status, 429)
        self.assertIn("too many", data["error"])

    def test_login_state_is_sanitised(self):
        status, _data = self.client.login()
        self.assertEqual(status, 200)
        status, data = self.client.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(data["plugs"][0]["name"], "Desk lamp")
        self.assertEqual(data["bulbs"][0]["unicast"], 2)
        self.assertEqual(data["bulbs"][0]["level_pct"], 60)
        self.assertEqual(data["retries"]["count"], 1)
        self.assertTrue(data["auth"])
        text = json.dumps(data)
        self.assertNotIn("key", text)
        self.assertNotIn("device_key", text)
        self.assertNotIn("a" * 32, text)

    def test_requires_custom_header(self):
        self.client.login()
        status, _data = self.client.request(
            "POST", "/api/plugs/switch",
            {"macs": [MAC], "value": 1},
            headers={"X-Requested-With": ""})
        self.assertEqual(status, 403)
        status, _data = self.client.request(
            "GET", "/api/bulbs/0x0002/status",
            headers={"X-Requested-With": ""})
        self.assertEqual(status, 403)

    def test_logout_requires_custom_header(self):
        self.client.login()
        status, _data = self.client.request(
            "POST", "/api/logout", {},
            headers={"X-Requested-With": ""})
        self.assertEqual(status, 403)
        status, _data = self.client.request("POST", "/api/logout", {})
        self.assertEqual(status, 200)

    # -- control ------------------------------------------------------
    def test_plug_switch(self):
        self.client.login()
        status, data = self.client.request(
            "POST", "/api/plugs/switch", {"macs": [MAC], "value": 1})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(self.hub.switch_calls[-1],
                         ([MAC], 1, "web"))
        status, data = self.client.request("GET", "/api/state")
        self.assertEqual(data["plugs"][0]["on"], 1)
        self.assertEqual(data["plugs"][0]["last"]["value"], 1)

    def test_all_plugs_switch(self):
        self.client.login()
        status, _data = self.client.request(
            "POST", "/api/plugs/switch", {"all": True, "value": 0})
        self.assertEqual(status, 200)
        self.assertEqual(self.hub.switch_calls[-1], (["*"], 0, "web"))

    def test_bulb_control_and_cached_state(self):
        self.client.login()
        status, data = self.client.request(
            "POST", "/api/bulbs/control",
            {"unicast": "0x0002", "action": "level", "value": 40})
        self.assertEqual(status, 200)
        self.assertEqual(self.hub._mesh.calls[-1], (2, "level", 40))
        self.assertEqual(data["status"]["level_pct"], 40)
        status, data = self.client.request("GET", "/api/state")
        self.assertEqual(data["bulbs"][0]["level_pct"], 40)

    def test_bulb_validation(self):
        self.client.login()
        status, data = self.client.request(
            "POST", "/api/bulbs/control",
            {"unicast": 2, "action": "level", "value": 140})
        self.assertEqual(status, 400)
        self.assertIn("brightness", data["error"])
        status, _data = self.client.request(
            "POST", "/api/bulbs/control",
            {"unicast": 2, "action": "boot"})
        self.assertEqual(status, 400)
        status, _data = self.client.request(
            "POST", "/api/bulbs/control",
            {"unicast": 2, "action": "power", "value": "false"})
        self.assertEqual(status, 400)

    def test_bulb_status_refresh(self):
        self.client.login()
        status, data = self.client.request(
            "GET", "/api/bulbs/0x0002/status")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"]["level_pct"], 35)
        status, data = self.client.request("GET", "/api/state")
        self.assertEqual(data["bulbs"][0]["level_pct"], 35)
        self.assertFalse(data["bulbs"][0]["on"])
        self.assertEqual(data["bulbs"][0]["temperature_range"],
                         [2200, 4000])

    # -- schedules ----------------------------------------------------
    def test_schedule_create_toggle_delete(self):
        self.client.login()
        status, data = self.client.request("POST", "/api/schedules", {
            "name": "Evening",
            "kind": "plug",
            "action": "on",
            "time": "19:30",
            "days": [0, 1, 2],
            "targets": ["DC:23:4F:4E:BF:05"],
            "repeats": 6,
            "hold": 0.4,
            "grace_minutes": 30,
            "value": None,
        })
        self.assertEqual(status, 200, data)
        schedules = data["schedules"]
        self.assertEqual(len(schedules), 1)
        self.assertEqual(schedules[0]["targets"], [MAC])
        self.assertTrue(schedules[0]["next"])
        stored = ScheduleStore(self.hub.schedule_store.path).all()
        self.assertEqual(len(stored), 1)
        schedule_id = schedules[0]["id"]

        status, data = self.client.request(
            "POST", f"/api/schedules/{schedule_id}/enabled",
            {"enabled": False})
        self.assertEqual(status, 200)
        self.assertFalse(data["schedules"][0]["enabled"])

        status, data = self.client.request(
            "DELETE", f"/api/schedules/{schedule_id}")
        self.assertEqual(status, 200)
        self.assertEqual(data["schedules"], [])
        self.assertEqual(ScheduleStore(self.hub.schedule_store.path).all(),
                         [])

    def test_schedule_temperature_and_colour(self):
        self.client.login()
        for action, value, text in (
                ("temperature", 2700, "2700 K"),
                ("colour", "#123456", "#123456")):
            status, data = self.client.request("POST", "/api/schedules", {
                "name": f"Bulb {action}",
                "kind": "mesh",
                "action": action,
                "value": value,
                "time": "21:00",
                "days": [0, 1],
                "targets": ["0x0002"],
                "repeats": 6,
                "hold": 0.4,
                "grace_minutes": 30,
            })
            self.assertEqual(status, 200, data)
            match = [item for item in data["schedules"]
                     if item["action"] == action]
            self.assertEqual(len(match), 1, data)
            self.assertEqual(match[0]["value"], value)
            self.assertEqual(match[0]["action_text"], text)
        stored = ScheduleStore(self.hub.schedule_store.path).all()
        self.assertEqual({item.action for item in stored},
                         {"temperature", "colour"})
        self.assertEqual({item.value for item in stored},
                         {2700, "#123456"})

    def test_schedule_multi_step_bulb_actions(self):
        self.client.login()
        steps = [
            {"action": "level", "value": 35},
            {"action": "temperature", "value": 3000},
            {"action": "colour", "value": "#123456"},
        ]
        status, data = self.client.request("POST", "/api/schedules", {
            "name": "Combo",
            "kind": "mesh",
            "action": "level",
            "value": 35,
            "steps": steps,
            "time": "20:30",
            "days": [0, 1],
            "targets": ["0x0002"],
            "repeats": 6,
            "hold": 0.4,
            "grace_minutes": 30,
        })
        self.assertEqual(status, 200, data)
        [item] = data["schedules"]
        self.assertEqual(item["steps"], steps)
        self.assertEqual(item["action_text"], "35% + 3000 K + #123456")
        stored = ScheduleStore(self.hub.schedule_store.path).all()
        self.assertEqual(stored[0].scheduled_action(), ("multi", steps))

    def test_schedule_edit_keeps_id(self):
        schedule = Schedule(name="Old", action="off", at="08:00",
                            days=[0], targets=["*"], kind="plug")
        store = ScheduleStore(self.hub.schedule_store.path)
        store.upsert(schedule)
        self.client.login()
        status, data = self.client.request("POST", "/api/schedules", {
            "id": schedule.id,
            "name": "New",
            "kind": "plug",
            "action": "on",
            "time": "09:15",
            "days": [1, 2],
            "targets": ["*"],
            "repeats": 4,
            "hold": 0.5,
            "grace_minutes": 10,
        })
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["schedules"]), 1)
        self.assertEqual(data["schedules"][0]["id"], schedule.id)
        self.assertEqual(data["schedules"][0]["name"], "New")

    def test_schedule_validation(self):
        self.client.login()
        status, data = self.client.request("POST", "/api/schedules", {
            "name": "Bad",
            "kind": "mesh",
            "action": "level",
            "value": 140,
            "time": "10:00",
            "days": [0],
            "targets": ["*"],
        })
        self.assertEqual(status, 400)
        self.assertIn("brightness", data["error"])
        status, data = self.client.request("POST", "/api/schedules", {
            "name": "Bad targets",
            "kind": "mesh",
            "action": "on",
            "time": "10:00",
            "days": [0],
            "targets": "0x0002",
        })
        self.assertEqual(status, 400)
        self.assertIn("targets", data["error"])
        self.assertEqual(ScheduleStore(self.hub.schedule_store.path).all(),
                         [])

    # -- retries ------------------------------------------------------
    def test_retry_cancel(self):
        self.client.login()
        status, data = self.client.request(
            "POST", "/api/retries/cancel",
            {"kind": "plug", "target": "DC:23:4F:4E:BF:05"})
        self.assertEqual(status, 200)
        self.assertEqual(self.hub.cancelled[-1],
                         ("plug", "DC:23:4F:4E:BF:05"))
        self.assertEqual(data["cancelled"], 1)

    # -- radio housekeeping ------------------------------------------
    def test_idle_mesh_release(self):
        self.server.IDLE_RELEASE = 0.15
        self.server.touch_mesh()
        deadline = time.time() + 3.0
        while not self.hub.released and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.hub.released)
        self.assertIn("web interface", self.hub.released[0][0])

    # -- assets -------------------------------------------------------
    def test_assets_and_missing_paths(self):
        self.client.login()
        status, data = self.client.request("GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn("PlugBeacon", data["_text"])
        status, _data = self.client.request("GET", "/../../etc/passwd")
        self.assertEqual(status, 404)
        status, _data = self.client.request("GET", "/app.css")
        self.assertEqual(status, 200)


class OpenWebServerTests(unittest.TestCase):
    """The page is usable without a password when none is configured."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.hub = _Hub(self.directory.name)
        config = webui.load_config(os.path.join(self.directory.name,
                                                "web.json"))
        config["enabled"] = True
        config["secret"] = ""
        self.assertFalse(config["password_hash"])
        self.server = webui.WebServer(
            self.hub, config, host="127.0.0.1", port=0).start()
        self.client = _Client(self.server.port)

    def tearDown(self):
        self.server.stop()
        self.directory.cleanup()

    def test_index_is_the_app_not_the_login_page(self):
        status, data = self.client.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("PlugBeacon", data["_text"])
        self.assertNotIn("Sign in", data["_text"])

    def test_state_needs_no_session(self):
        status, data = self.client.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(data["plugs"][0]["name"], "Desk lamp")
        self.assertEqual(data["bulbs"][0]["unicast"], 2)
        self.assertFalse(data["auth"])

    def test_control_works_with_csrf_header_only(self):
        status, data = self.client.request(
            "POST", "/api/plugs/switch", {"macs": [MAC], "value": 1})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(self.hub.switch_calls[-1], ([MAC], 1, "web"))

        status, _data = self.client.request(
            "POST", "/api/plugs/switch", {"macs": [MAC], "value": 1},
            headers={"X-Requested-With": ""})
        self.assertEqual(status, 403)

        status, data = self.client.request(
            "POST", "/api/bulbs/control",
            {"unicast": "0x0002", "action": "level", "value": 40})
        self.assertEqual(status, 200)
        self.assertEqual(self.hub._mesh.calls[-1], (2, "level", 40))

    def test_login_is_rejected_when_open(self):
        status, data = self.client.request(
            "POST", "/api/login", {"password": ""})
        self.assertEqual(status, 400)
        self.assertIn("open", data["error"])

    def test_assets_need_no_session(self):
        status, data = self.client.request("GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertIn("PlugBeacon", data["_text"])


if __name__ == "__main__":
    unittest.main()
