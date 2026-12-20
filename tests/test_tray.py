"""Offline tests for tray backend selection and menu popup handling."""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

from plugbeacon import tray


class PreferredBackendTests(unittest.TestCase):
    def _choose(self, env: dict[str, str], *, x11: bool = True,
                override: str = "auto") -> str:
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(tray.paths, "env", return_value=override), \
                mock.patch.object(tray, "_x11_tray_available",
                                   return_value=x11):
            return tray.preferred_backend()

    def test_cinnamon_prefers_appindicator_even_with_xembed_tray(self) -> None:
        for desktop in ("X-Cinnamon", "cinnamon", "X-Cinnamon:Unity",
                        "cinnamon2d"):
            with self.subTest(desktop=desktop):
                self.assertEqual(
                    self._choose({"XDG_CURRENT_DESKTOP": desktop}),
                    "appindicator")

    def test_cinnamon_session_variable_is_enough(self) -> None:
        self.assertEqual(
            self._choose({"DESKTOP_SESSION": "cinnamon"}), "appindicator")

    def test_other_x11_desktops_keep_the_gtk_status_icon(self) -> None:
        self.assertEqual(
            self._choose({"XDG_CURRENT_DESKTOP": "XFCE"}), "gtk")

    def test_without_an_xembed_tray_the_default_backend_is_used(self) -> None:
        self.assertEqual(
            self._choose({"XDG_CURRENT_DESKTOP": "XFCE"}, x11=False),
            "default")

    def test_an_explicit_override_wins(self) -> None:
        self.assertEqual(
            self._choose({"XDG_CURRENT_DESKTOP": "X-Cinnamon"},
                         override="gtk"), "gtk")
        self.assertEqual(
            self._choose({"XDG_CURRENT_DESKTOP": "XFCE"},
                         override="appindicator"), "appindicator")

    def test_windows_keeps_the_pystray_default(self) -> None:
        with mock.patch.object(tray.os, "name", "nt"):
            self.assertEqual(tray.preferred_backend(), "default")


class GtkPopupTests(unittest.TestCase):
    def test_popup_uses_the_signal_button_and_time(self) -> None:
        calls = []

        class _Menu:
            def popup(self, *args):
                calls.append(args)

        class _Gtk:
            class StatusIcon:
                @staticmethod
                def position_menu(*_args):
                    return None

        class _Icon:
            pass

        backend = SimpleNamespace(Gtk=_Gtk, Icon=_Icon)
        tray._fix_gtk_popup(backend)

        icon = _Icon()
        icon._menu_handle = _Menu()
        icon._status_icon = "status-icon"
        icon._on_status_icon_popup_menu("status-icon", 3, 123456)

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-2:], (3, 123456))
        self.assertEqual(calls[0][2], _Gtk.StatusIcon.position_menu)


if __name__ == "__main__":
    unittest.main()
