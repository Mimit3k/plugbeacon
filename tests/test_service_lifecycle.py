"""Offline tests for service lifecycle helpers.

Run with the project's normal Python:

    python3 -m unittest discover -s tests -v

These tests never touch Bluetooth hardware or a running service.
"""
from __future__ import annotations

import os
import subprocess
import sys
import unittest

from plugbeacon.service import _process_alive
from plugbeacon.service_client import service_autostart_enabled


class ProcessAliveTests(unittest.TestCase):
    def test_current_process_is_alive(self):
        self.assertTrue(_process_alive(os.getpid()))

    def test_exited_process_is_not_alive(self):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            self.assertTrue(_process_alive(child.pid))
        finally:
            child.terminate()
            child.wait(timeout=10)
        self.assertFalse(_process_alive(child.pid))
        self.assertFalse(_process_alive(0))
        self.assertFalse(_process_alive(-1))


class AutostartSettingTests(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.get("PLUGBEACON_AUTO_SERVICE")

    def tearDown(self):
        if self._saved is None:
            os.environ.pop("PLUGBEACON_AUTO_SERVICE", None)
        else:
            os.environ["PLUGBEACON_AUTO_SERVICE"] = self._saved

    def test_false_values_disable_autostart(self):
        for value in ("0", "no", "false", "off", "disabled"):
            os.environ["PLUGBEACON_AUTO_SERVICE"] = value
            self.assertFalse(service_autostart_enabled(), value)

    def test_true_values_force_autostart(self):
        for value in ("1", "yes", "true", "on", "enabled"):
            os.environ["PLUGBEACON_AUTO_SERVICE"] = value
            self.assertTrue(service_autostart_enabled(), value)


if __name__ == "__main__":
    unittest.main()
