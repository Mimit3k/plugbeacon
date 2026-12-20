"""PlugBeacon — a small local GUI for Tuya Beacon plugs and mesh bulbs.

Run with ``./plugbeacon-gui`` (Linux) or ``plugbeacon-gui.cmd`` (Windows).

The GUI keeps a continuous BLE scan running, controls saved plugs and mesh
bulbs from one list, provisions new devices, and exports/imports plug keys
or mesh backups.
"""
from __future__ import annotations

import json
import os
import queue
import re
import secrets
import threading
import time
import webbrowser
from datetime import datetime

try:
    import tkinter as tk
    from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk
except ImportError as exc:  # pragma: no cover - depends on the host
    raise SystemExit(
        "Tkinter is not available for this Python.\n"
        "\n"
        "Install the Tk bindings for the python3 you are running:\n"
        "  Debian/Ubuntu:  sudo apt install python3-tk\n"
        "  Fedora:         sudo dnf install python3-tkinter\n"
        "  Arch/Manjaro:   sudo pacman -S tk\n"
        "  openSUSE:       sudo zypper install python3-tk\n"
        "\n"
        "Tkinter cannot be installed with pip.  If you use a virtual\n"
        "environment, install the OS package and create the venv with:\n"
        "  python3 -m venv --system-site-packages <venv>\n"
        "\n"
        "Check with:  python3 -c \"import tkinter; print(tkinter.TkVersion)\"\n"
        "Windows: the official python.org installer includes Tk.\n"
        f"({exc})"
    ) from exc

from plugbeacon import paths
from plugbeacon import radio
from plugbeacon import service_client
from plugbeacon import tray as tray_module
from plugbeacon import webui
from plugbeacon.beacon import PAIR_KEY, crc, encode
from plugbeacon.commands import send_switch, target_macs
from plugbeacon.devices import (
    DeviceStore,
    format_mac,
    normalize_mac,
    time_sequence,
)
from plugbeacon.schedules import (
    DAY_NAMES,
    Schedule,
    ScheduleStore,
    describe_targets,
    format_days,
    local_zone,
    parse_unicast,
    stamp,
)
from plugbeacon.service_client import (
    ServiceError,
    ServiceManager,
    ServiceTransport,
    service_autostart_enabled,
)
from plugbeacon.bridge import (
    BridgeTransport,
    load_config,
    save_bridge_config,
    save_hci_config,
    save_local_config,
    save_winrt_config,
)
from plugbeacon.transport import (
    STALE_AFTER,
    TARGET,
    LinuxTransport,
    TransportError,
    UsbHciTransport,
    WindowsTransport,
    get_transport,
)

PROVISION_WAIT = 180.0
PROVISION_VERIFY = 30.0
FRESH_AFTER = 10.0
_HEX_COLOUR = re.compile(r"#[0-9a-fA-F]{6}\Z")


def _is_hex_colour(value) -> bool:
    """True for ``#rrggbb``; the mesh stack accepts no other spelling."""
    return bool(_HEX_COLOUR.match(str(value or "").strip()))


def _ago(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 1.5:
        return "now"
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def _status_text(advert, age: float) -> str:
    if advert is None or age > STALE_AFTER:
        return "not seen"
    if advert.status == 0x01:
        return "pairing"
    if advert.status == 0x04:
        return "ready"
    return f"status 0x{advert.status:02x}"


class Scanner:
    """Continuously scan in a background thread and cache the newest adverts."""

    def __init__(self, transport, log):
        self.transport = transport
        self.log = log
        self._adverts: dict[str, object] = {}
        self._lock = threading.Lock()
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        # Allow a paused scanner (window hidden in the tray) to resume.
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="plugbeacon-scan", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify_all()

    def clear(self) -> None:
        """Forget cached adverts when scanning pauses."""
        with self._lock:
            self._adverts.clear()

    def join(self, timeout: float = 2.0) -> None:
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.transport.scan(self._on_advert, self._stop)
                if not self._stop.is_set():
                    self.log("scan stopped unexpectedly; restarting")
            except Exception as exc:  # keep the GUI alive on adapter hiccups
                self.log(f"scan error: {exc}")
                self._stop.wait(2.0)

    def _on_advert(self, advert) -> None:
        with self._lock:
            self._adverts[advert.mac] = advert
        with self._condition:
            self._condition.notify_all()

    def snapshot(self, max_age: float | None = None) -> list:
        now = time.time()
        with self._lock:
            adverts = list(self._adverts.values())
        if max_age is None:
            return adverts
        return [advert for advert in adverts if now - advert.seen <= max_age]

    def wait_for(self, predicate, timeout: float):
        deadline = time.time() + timeout
        while True:
            now = time.time()
            candidates = self.snapshot(max_age=STALE_AFTER)
            for advert in sorted(candidates, key=lambda a: a.seen, reverse=True):
                if predicate(advert):
                    return advert
            remaining = deadline - now
            if remaining <= 0:
                return None
            with self._condition:
                self._condition.wait(min(0.3, remaining))


class RadioDialog(tk.Toplevel):
    """Choose the radio backend: local, USB raw HCI, WinRT scan, or bridge."""

    def __init__(self, app: "PlugBeaconApp"):
        super().__init__(app)
        self.app = app
        self._hci_infos = []
        self.title("Radio")
        self.transient(app)
        self.resizable(False, False)
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.grab_set()

    def _build(self) -> None:
        config = load_config()
        current = self.app.transport

        frame = ttk.Frame(self, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        ttk.Label(
            frame, justify="left", wraplength=560,
            text=f"Current: {current.name}\n{self.app.radio_message}",
        ).grid(row=0, column=0, columnspan=2, sticky="w")

        if isinstance(current, ServiceTransport):
            mode = "service"
        elif isinstance(current, BridgeTransport):
            mode = "bridge"
        elif isinstance(current, UsbHciTransport):
            mode = "hci"
        elif isinstance(current, WindowsTransport):
            mode = "winrt"
        else:
            mode = "local"
        self.mode_var = tk.StringVar(value=mode)

        modes = ttk.Frame(frame)
        modes.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self._service_button = ttk.Radiobutton(
            modes, text="Use the PlugBeacon background service",
            variable=self.mode_var, value="service",
            command=self._mode_changed)
        self._local_button = ttk.Radiobutton(
            modes, text="Use this computer's Bluetooth adapter (Linux BlueZ)",
            variable=self.mode_var, value="local",
            command=self._mode_changed)
        hci_text = ("Use a USB Bluetooth dongle (standalone Windows raw HCI)"
                    if os.name == "nt"
                    else "Use a USB Bluetooth dongle (raw HCI, testing)")
        self._hci_button = ttk.Radiobutton(
            modes, text=hci_text, variable=self.mode_var, value="hci",
            command=self._mode_changed)
        self._winrt_button = ttk.Radiobutton(
            modes, text="Scan only with Windows Bluetooth (cannot send)",
            variable=self.mode_var, value="winrt",
            command=self._mode_changed)
        self._bridge_button = ttk.Radiobutton(
            modes, text="Use a Linux radio bridge", variable=self.mode_var,
            value="bridge", command=self._mode_changed)
        for button in (self._service_button, self._local_button,
                       self._hci_button, self._winrt_button,
                       self._bridge_button):
            button.pack(anchor="w")
        if os.name == "nt":
            self._local_button.pack_forget()
        else:
            self._winrt_button.pack_forget()

        # -- raw HCI dongle details --------------------------------------
        self._hci_frame = ttk.Frame(frame)
        self._hci_frame.grid(row=2, column=0, columnspan=2, sticky="ew",
                             pady=(6, 0))
        self._hci_frame.columnconfigure(1, weight=1)
        ttk.Label(self._hci_frame, text="Dongle:").grid(
            row=0, column=0, sticky="w")
        self.hci_combo = ttk.Combobox(self._hci_frame, state="readonly")
        self.hci_combo.grid(row=0, column=1, sticky="ew", padx=(6, 6))
        self.hci_refresh = ttk.Button(
            self._hci_frame, text="Refresh",
            command=self._refresh_hci_devices)
        self.hci_refresh.grid(row=0, column=2, sticky="w")
        self.hci_status = ttk.Label(
            self._hci_frame, text="", foreground="#555555",
            justify="left", wraplength=540)
        self.hci_status.grid(row=1, column=0, columnspan=3, sticky="w",
                             pady=(4, 0))
        ttk.Label(
            self._hci_frame, justify="left", wraplength=540,
            foreground="#555555",
            text=(
                "Standalone Windows: bind a dedicated USB Bluetooth dongle to "
                "WinUSB with Zadig (Options → List All Devices → select the "
                "dongle → WinUSB → Replace Driver).  The dongle then stops "
                "appearing in Windows Bluetooth settings; that is expected.  "
                "Do not do this to your built-in adapter or your only dongle."
                if os.name == "nt" else
                "Linux testing backend: raw-HCI USB access usually needs root "
                "(or a udev rule) and detaches the kernel driver while in "
                "use.  Normal Linux use should stay on BlueZ."
            ),
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # -- WinRT scan-only note ----------------------------------------
        self._winrt_frame = ttk.Frame(frame)
        self._winrt_frame.grid(row=3, column=0, columnspan=2, sticky="ew",
                               pady=(6, 0))
        ttk.Label(
            self._winrt_frame, justify="left", wraplength=540,
            foreground="#555555",
            text=(
                "WinRT can list devices but cannot transmit Tuya Beacon "
                "frames.  Choose a raw-HCI USB dongle for control, or use a "
                "Linux radio bridge."
            ),
        ).pack(anchor="w")

        # -- bridge details ----------------------------------------------
        self._bridge_frame = ttk.Frame(frame)
        self._bridge_frame.grid(row=4, column=0, columnspan=2, sticky="ew",
                                pady=(6, 0))
        self._bridge_frame.columnconfigure(1, weight=1)
        ttk.Label(self._bridge_frame, text="Bridge host:").grid(
            row=0, column=0, sticky="w")
        self.host_var = tk.StringVar(
            value=str(config.get("host") or "127.0.0.1"))
        self.host_entry = ttk.Entry(self._bridge_frame,
                                    textvariable=self.host_var, width=30)
        self.host_entry.grid(row=0, column=1, sticky="w", padx=(6, 0))
        ttk.Label(self._bridge_frame, text="Port:").grid(
            row=1, column=0, sticky="w", pady=(4, 0))
        self.port_var = tk.StringVar(value=str(config.get("port") or 8765))
        self.port_entry = ttk.Entry(self._bridge_frame,
                                    textvariable=self.port_var, width=10)
        self.port_entry.grid(row=1, column=1, sticky="w", padx=(6, 0),
                             pady=(4, 0))
        ttk.Label(self._bridge_frame, text="Token:").grid(
            row=2, column=0, sticky="w", pady=(4, 0))
        self.token_var = tk.StringVar(value=str(config.get("token") or ""))
        self.token_entry = ttk.Entry(self._bridge_frame,
                                     textvariable=self.token_var, width=30,
                                     show="*")
        self.token_entry.grid(row=2, column=1, sticky="w", padx=(6, 0),
                              pady=(4, 0))
        ttk.Label(
            self._bridge_frame, justify="left", wraplength=540,
            foreground="#555555",
            text=(
                "On the Linux machine run:\n"
                "    python3 -m plugbeacon.bridge --host 0.0.0.0 "
                "--token SECRET\n"
                "Then connect here using that machine's address and token.  "
                "The bridge protocol is unencrypted; use an SSH tunnel or a "
                "trusted network."
            ),
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # -- background service ------------------------------------------
        self._service_frame = ttk.Frame(frame)
        self._service_frame.grid(row=5, column=0, columnspan=2, sticky="ew",
                                 pady=(6, 0))
        self.service_info_label = ttk.Label(
            self._service_frame, justify="left", wraplength=540,
            foreground="#333333", text="")
        self.service_info_label.pack(anchor="w")
        ttk.Button(
            self._service_frame, text="Manage service…",
            command=self._open_service).pack(anchor="w", pady=(6, 0))

        self.buttons = ttk.Frame(frame)
        self.buttons.grid(row=6, column=0, columnspan=2, sticky="ew",
                          pady=(12, 0))
        ttk.Button(self.buttons, text="Apply",
                   command=self._apply).pack(side="left")
        ttk.Button(self.buttons, text="Cancel",
                   command=self._close).pack(side="left", padx=(6, 0))

        self._refresh_hci_devices()
        self._refresh_service_label()
        self._mode_changed()

    # -- raw-HCI device list ---------------------------------------------
    def _refresh_hci_devices(self) -> None:
        try:
            from plugbeacon.hci_usb import find_devices
            infos = find_devices()
            error = ""
        except Exception as exc:
            infos = []
            error = str(exc)
        self._hci_infos = infos
        labels = [info.label for info in infos]
        self.hci_combo.configure(values=labels)
        selected = 0
        if isinstance(self.app.transport, UsbHciTransport):
            wanted = self.app.transport.selection
            for index, info in enumerate(infos):
                config = info.to_config()
                if all(config.get(key) == wanted.get(key)
                       for key in ("vid", "pid", "serial", "interface")
                       if key in wanted):
                    selected = index
                    break
        if labels:
            self.hci_combo.current(selected)
            self.hci_status.configure(
                text=f"{len(labels)} raw-HCI USB interface(s) found.  "
                     "If the list is empty, bind the dongle to WinUSB with "
                     "Zadig and press Refresh.")
        else:
            self.hci_combo.set("")
            if error:
                detail = f"USB scan failed: {error}"
            elif os.name == "nt":
                detail = ("No WinUSB Bluetooth dongle found.  Bind a "
                          "dedicated dongle to WinUSB with Zadig, then press "
                          "Refresh.")
            else:
                detail = ("No raw-HCI USB dongle available to this user "
                          "(permission denied is common).  Normal Linux use "
                          "should stay on BlueZ.")
            self.hci_status.configure(text=detail)

    def _refresh_service_label(self) -> None:
        info = self.app.service_manager.info()
        running = False
        if info is not None:
            running = self.app.service_manager.ping(info, timeout=0.8)[0]
        if running:
            text = (
                f"Service running at "
                f"{self.app.service_manager.endpoint(info)} "
                f"(pid {info.get('pid')}).  It owns the radio and runs the "
                "schedules.  The GUI, headless CLI, and schedules all share it.")
        else:
            text = (
                "Service is not running.  Start it from Service… to run "
                "schedules and share one radio between the GUI and "
                "plugbeacon-ctl.")
        self.service_info_label.configure(text=text)

    def _open_service(self) -> None:
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()
        self.app.open_service_dialog()

    def _mode_changed(self) -> None:
        mode = self.mode_var.get()
        if mode == "hci":
            self._hci_frame.grid()
        else:
            self._hci_frame.grid_remove()
        if mode == "winrt":
            self._winrt_frame.grid()
        else:
            self._winrt_frame.grid_remove()
        if mode == "bridge":
            self._bridge_frame.grid()
        else:
            self._bridge_frame.grid_remove()
        if mode == "service":
            self._service_frame.grid()
        else:
            self._service_frame.grid_remove()

        bridge_state = "normal" if mode == "bridge" else "disabled"
        for widget in (self.host_entry, self.port_entry, self.token_entry):
            widget.configure(state=bridge_state)
        hci_state = "readonly" if mode == "hci" else "disabled"
        self.hci_combo.configure(state=hci_state)
        self.hci_refresh.configure(
            state="normal" if mode == "hci" else "disabled")

    # -- apply -----------------------------------------------------------
    def _apply(self) -> None:
        mode = self.mode_var.get()

        if mode == "service":
            info = self.app.service_manager.info()
            ok, detail = self.app.service_manager.ping(info, timeout=2.0)
            if not ok:
                messagebox.showerror(
                    "Service unavailable",
                    str(detail) + "\n\nUse Service… to start the background "
                    "service first.", parent=self)
                return
            try:
                self.app.use_service(info)
            except Exception as exc:
                messagebox.showerror("Service unavailable", str(exc),
                                     parent=self)
                return
            self._close()
            return

        # Only one process may own the radio (especially a WinUSB dongle), so
        # stop the service before opening a local backend.
        if self.app.service_manager.is_running():
            if not messagebox.askyesno(
                    "Stop the service?",
                    "The PlugBeacon service is running and owns the radio.\n\n"
                    "Stop it and use this radio in the GUI instead?  Schedules "
                    "will not run until the service is started again.",
                    parent=self):
                return
            try:
                self.app.service_manager.stop()
            except Exception as exc:
                messagebox.showerror("Could not stop the service", str(exc),
                                     parent=self)
                return
            # The user explicitly chose a local backend; quitting must not
            # stop a service again (it is already gone).
            self.app._service_owned = False

        if mode == "local":
            if os.name == "nt":
                messagebox.showerror(
                    "Not available on Windows",
                    "Windows cannot broadcast Tuya Beacon frames.  Use a "
                    "raw-HCI USB dongle or a Linux radio bridge.", parent=self)
                return
            transport = LinuxTransport()
            ok, message = transport.available()
            if not ok:
                messagebox.showerror("Local radio unavailable", message,
                                     parent=self)
                return
            save_local_config()
            self.app.change_transport(transport)
            self._close()
            return

        if mode == "winrt":
            transport = WindowsTransport()
            ok, message = transport.available()
            if not ok:
                messagebox.showerror("Windows Bluetooth unavailable", message,
                                     parent=self)
                return
            save_winrt_config()
            self.app.change_transport(transport)
            self._close()
            return

        if mode == "hci":
            index = self.hci_combo.current()
            if index < 0 or index >= len(self._hci_infos):
                messagebox.showerror(
                    "No dongle selected",
                    "No raw-HCI USB dongle is available.  Bind a dedicated "
                    "Bluetooth dongle to WinUSB with Zadig, press Refresh, "
                    "then select it.", parent=self)
                return
            info = self._hci_infos[index]
            transport = UsbHciTransport(info.to_config(), log=self.app.log)
            ok, message = transport.available()
            if not ok:
                transport.close()
                messagebox.showerror(
                    "Dongle unavailable",
                    message + "\n\nBind the dongle to WinUSB with Zadig and "
                    "make sure no other program is using it.", parent=self)
                return
            save_hci_config(info)
            self.app.change_transport(transport)
            self._close()
            return

        host = self.host_var.get().strip()
        token = self.token_var.get()
        try:
            port = int(self.port_var.get())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid port",
                                 "Use a TCP port between 1 and 65535.",
                                 parent=self)
            return
        if not host:
            messagebox.showerror("Invalid host",
                                 "Enter the bridge machine's hostname or IP.",
                                 parent=self)
            return
        transport = BridgeTransport(host, port, token)
        ok, message = transport.available()
        if not ok:
            messagebox.showerror("Bridge unavailable", message, parent=self)
            return
        save_bridge_config(host, port, token)
        self.app.change_transport(transport)
        self._close()

    def _close(self) -> None:
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()


class CommandErrorDialog(tk.Toplevel):
    """A failed radio command, with copyable repair instructions."""

    def __init__(self, app: "PlugBeaconApp", title: str, message: str,
                 commands: str = "") -> None:
        super().__init__(app)
        self.app = app
        self.title(title)
        self.transient(app)
        self.resizable(True, True)
        self._commands = commands
        self._closed = False
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        header = ttk.Frame(self, padding=(12, 12, 12, 6))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(
            header, text=title, font=("TkDefaultFont", 12, "bold"),
            foreground="#b00020").grid(row=0, column=0, sticky="w")
        ttk.Label(
            header, text="The plug may not have received the command.",
            foreground="#333333").grid(row=1, column=0, sticky="w",
                                       pady=(3, 0))

        body = ttk.Frame(self, padding=(12, 0, 12, 6))
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.text = tk.Text(body, height=18, width=88, wrap="word",
                            relief="flat", background="#f7f7f7",
                            padx=8, pady=8)
        self.text.grid(row=0, column=0, sticky="nsew")
        self.text.insert("1.0", message)
        self.text.configure(state="disabled")
        scroll = ttk.Scrollbar(body, orient="vertical",
                               command=self.text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.text.configure(yscrollcommand=scroll.set)

        buttons = ttk.Frame(self, padding=(12, 0, 12, 12))
        buttons.grid(row=2, column=0, sticky="ew")
        self.copy_button = ttk.Button(
            buttons, text="Copy fix commands", command=self._copy,
            state="normal" if commands else "disabled")
        self.copy_button.pack(side="left")
        ttk.Button(buttons, text="Close",
                   command=self._close).pack(side="right")
        self.bind("<Escape>", lambda _event: self._close())
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.grab_set()

    def _copy(self) -> None:
        if not self._commands:
            return
        self.clipboard_clear()
        self.clipboard_append(self._commands)
        self.update()
        self.copy_button.configure(text="Copied")

        def restore():
            if not self._closed:
                self.copy_button.configure(text="Copy fix commands")

        self.after(1400, restore)

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()
        if getattr(self.app, "_command_error", None) is self:
            self.app._command_error = None


class ServiceDialog(tk.Toplevel):
    """Start/stop/restart the background radio + schedule service."""

    def __init__(self, app: "PlugBeaconApp"):
        super().__init__(app)
        self.app = app
        self.title("PlugBeacon service")
        self.transient(app)
        self.resizable(True, True)
        self._closed = False
        self._busy = False
        self._running = False
        self._released = False
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.grab_set()
        self.after(150, self._refresh)

    def _build(self) -> None:
        frame = ttk.Frame(self, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)

        self.state_label = ttk.Label(
            frame, text="Checking…", font=("TkDefaultFont", 13, "bold"))
        self.state_label.grid(row=0, column=0, sticky="w")
        self.detail_label = ttk.Label(
            frame, text="", justify="left", wraplength=620,
            foreground="#333333")
        self.detail_label.grid(row=1, column=0, sticky="w", pady=(6, 8))

        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=0, sticky="ew")
        self.start_button = ttk.Button(
            buttons, text="Start", command=lambda: self._run("start"))
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            buttons, text="Stop", command=lambda: self._run("stop"))
        self.stop_button.pack(side="left", padx=(6, 0))
        self.restart_button = ttk.Button(
            buttons, text="Restart", command=lambda: self._run("restart"))
        self.restart_button.pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Refresh",
                   command=self._refresh).pack(side="left", padx=(6, 0))
        ttk.Separator(buttons, orient="vertical").pack(
            side="left", fill="y", padx=10)
        ttk.Button(buttons, text="Schedules…",
                   command=self._open_schedules).pack(side="left")
        ttk.Button(buttons, text="Close",
                   command=self._close).pack(side="right")

        web = ttk.LabelFrame(
            frame, text="Web control on the local network", padding=8)
        web.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        web.columnconfigure(1, weight=1)
        self.web_var = tk.BooleanVar(value=False)
        self.web_port = tk.StringVar(value=str(webui.DEFAULT_PORT))
        self.web_auth = tk.BooleanVar(value=True)
        self.web_password = tk.StringVar()
        self.web_note = tk.StringVar(value="")
        self.web_check = ttk.Checkbutton(
            web, text="Enable the phone/tablet page",
            variable=self.web_var, command=self._web_toggle)
        self.web_check.grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(web, text="Port:").grid(
            row=1, column=0, sticky="w", pady=(6, 0))
        self.web_port_entry = ttk.Entry(
            web, textvariable=self.web_port, width=8)
        self.web_port_entry.grid(row=1, column=1, sticky="w", pady=(6, 0))
        self.web_auth_check = ttk.Checkbutton(
            web, text="Require a password (recommended)",
            variable=self.web_auth, command=self._web_toggle)
        self.web_auth_check.grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(web, text="Password:").grid(
            row=3, column=0, sticky="w", pady=(6, 0))
        self.web_password_entry = ttk.Entry(
            web, textvariable=self.web_password, show="•", width=26)
        self.web_password_entry.grid(
            row=3, column=1, sticky="w", pady=(6, 0))
        self.web_keep_label = ttk.Label(
            web, text="", foreground="#555555")
        self.web_keep_label.grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self.web_note_label = ttk.Label(
            web, textvariable=self.web_note, foreground="#555555",
            justify="left", wraplength=540)
        self.web_note_label.grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(4, 0))
        web_buttons = ttk.Frame(web)
        web_buttons.grid(row=6, column=0, columnspan=2, sticky="w",
                         pady=(6, 0))
        ttk.Button(web_buttons, text="Save web settings",
                   command=self._save_web).pack(side="left")
        ttk.Button(web_buttons, text="Open page",
                   command=self._open_web).pack(side="left", padx=(6, 0))
        self._load_web()

        log_frame = ttk.LabelFrame(frame, text="Service log (tail)", padding=6)
        log_frame.grid(row=4, column=0, sticky="nsew", pady=(12, 0))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, height=12, width=92, wrap="none",
                                state="disabled", relief="flat",
                                background="#f7f7f7")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(log_frame, orient="vertical",
                               command=self.log_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set)
        frame.rowconfigure(4, weight=1)

    def _set_buttons(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in (self.start_button, self.stop_button,
                       self.restart_button):
            widget.configure(state=state)

    def _refresh(self) -> None:
        if self._closed:
            return
        if self._busy:
            self.after(700, self._refresh)
            return
        info = self.app.service_manager.info()
        running = False
        status = {}
        if info is not None:
            running = self.app.service_manager.ping(info, timeout=0.8)[0]
            if running:
                try:
                    status = self.app.service_manager.status()
                except Exception:
                    status = {}
        self._running = running
        if running:
            uptime = float(status.get("uptime") or 0)
            self.state_label.configure(text="Running", foreground="#1a7f37")
            lines = [
                f"Endpoint: {self.app.service_manager.endpoint(info)}",
                f"PID: {status.get('pid') or info.get('pid')}   "
                f"uptime: {uptime / 60:.0f} min",
                f"Radio: {status.get('radio') or '—'}",
                "Schedules: " + ", ".join(
                    f"{item['name']} "
                    f"({item.get('action_text') or item['action'].upper()} "
                    f"{item['time']})"
                    for item in status.get("schedules") or []
                ) if status.get("schedules") else "Schedules: none",
            ]
            next_runs = [item for item in status.get("schedules") or []
                         if item.get("enabled") and item.get("next")]
            if next_runs:
                next_runs.sort(
                    key=lambda item: datetime.fromisoformat(item["next"]))
                item = next_runs[0]
                lines.append(
                    "Next run: "
                    f"{stamp(datetime.fromisoformat(item['next']))} — "
                    f"{item['name']}")
            if status.get("last_error"):
                lines.append(f"Last error: {status['last_error']}")
            mesh = status.get("mesh") or {}
            if mesh:
                link = "connected" if mesh.get("connected") else "idle"
                line = (f"Mesh: {mesh.get('bulbs', 0)} bulb(s), link {link}")
                if mesh.get("error"):
                    line += f" — {mesh['error']}"
                lines.append(line)
            web_config = getattr(self, "_web_config", None) or {}
            if web_config.get("enabled"):
                urls = getattr(self, "_web_urls", [])
                line = ("Web: " + (urls[0] if urls
                                  else f"port {web_config.get('port')}"))
                if not web_config.get("password_hash"):
                    line += " (no password)"
                lines.append(line)
            self.detail_label.configure(text="\n".join(lines))
            self.start_button.configure(state="disabled")
            self.stop_button.configure(state="normal")
            self.restart_button.configure(state="normal")
        else:
            self.state_label.configure(text="Stopped", foreground="#b00020")
            detail = (
                "The service is not running.  Start it to run schedules and to "
                "let this GUI and plugbeacon-ctl share one radio.\n\n"
                f"Schedules file: {self.app.schedule_store.path}"
            )
            if info is not None:
                detail += "\nThe service.json file is stale; Start replaces it."
            self.detail_label.configure(text=detail)
            self.start_button.configure(state="normal")
            self.stop_button.configure(state="disabled")
            self.restart_button.configure(state="disabled")
        tail = self.app.service_manager.tail_log(20)
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        if tail:
            self.log_text.insert("end", tail + "\n")
        else:
            self.log_text.insert("end", f"(no log yet at "
                                        f"{self.app.service_manager.log_path})\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        self._refresh_web_note()
        self.after(1800, self._refresh)

    def _run(self, action: str) -> None:
        if self._busy:
            return
        if self.app._busy:
            messagebox.showinfo(
                "Please wait", "A radio command is still running.", parent=self)
            return
        if getattr(self.app, "_service_action", False):
            messagebox.showinfo(
                "Please wait", "A service action is already running.",
                parent=self)
            return
        self.app._service_action = True
        was_service = self.app.is_service_mode()
        owned = self.app._service_owned
        watch = os.getpid() if (not was_service or owned) else None
        self._released = False
        if action in ("start", "restart") and not was_service:
            # Release the local radio first; the WinUSB dongle is exclusive.
            self.app.release_radio()
            self._released = True
        self._busy = True
        self._set_buttons(False)
        label = {"start": "Starting…", "stop": "Stopping…",
                 "restart": "Restarting…"}.get(action, action.title())
        self.state_label.configure(text=label, foreground="#b35900")

        def work():
            try:
                if action == "stop":
                    self.app.service_manager.stop()
                    info = None
                elif action == "restart":
                    info = self.app.service_manager.restart(
                        wait=15.0, exit_with_pid=watch)
                else:
                    info = self.app.service_manager.start(
                        wait=15.0, exit_with_pid=watch)
                self.app.post(lambda: self._finish(action, info, None,
                                                   was_service))
            except Exception as exc:
                # ``exc`` is cleared when the except block ends, so keep the
                # message now; the callback runs later in the Tk main loop.
                error = str(exc)
                self.app.post(lambda: self._finish(action, None, error,
                                                   was_service))

        threading.Thread(target=work, daemon=True).start()

    def _finish(self, action: str, info, error, was_service: bool) -> None:
        self.app._service_action = False
        if self._closed:
            return
        self._busy = False
        if error:
            if self._released or was_service:
                self.app.restore_local_transport()
            self.state_label.configure(text="Failed", foreground="#b00020")
            messagebox.showerror("Service error", error, parent=self)
            self._refresh()
            return
        self._released = False
        try:
            if action in ("start", "restart") and info is not None:
                if not was_service:
                    self.app._service_owned = True
                self.app.use_service(info)
            elif action == "stop" and was_service:
                self.app._service_owned = False
                self.app.restore_local_transport()
        except Exception as exc:
            messagebox.showerror("Radio error", str(exc), parent=self)
        self._refresh()

    def _open_schedules(self) -> None:
        self.grab_release()
        self._closed = True
        self.destroy()
        self.app.open_schedules_dialog()

    # -- web interface settings -----------------------------------------
    def _load_web(self) -> None:
        config = webui.load_config()
        self._web_config = config
        enabled = bool(config.get("enabled"))
        has_password = bool(config.get("password_hash"))
        self._web_urls = webui.describe_urls(config) if enabled else []
        self.web_var.set(enabled)
        self.web_port.set(str(config.get("port") or webui.DEFAULT_PORT))
        # A page that is already open stays unchecked; a disabled page
        # defaults to requiring a password so enabling it stays safe.
        self.web_auth.set(has_password or not enabled)
        self.web_password.set("")
        self.web_keep_label.configure(
            text=("Leave the password blank to keep the current one."
                  if has_password
                  else "Optional. Turn off “Require a password” to allow "
                       "open access on the LAN."))
        self._web_toggle()
        self._refresh_web_note()

    def _web_toggle(self) -> None:
        enabled = self.web_var.get()
        state = "normal" if enabled else "disabled"
        self.web_port_entry.configure(state=state)
        self.web_auth_check.configure(state=state)
        password_state = ("normal" if enabled and self.web_auth.get()
                          else "disabled")
        self.web_password_entry.configure(state=password_state)

    def _refresh_web_note(self) -> None:
        config = getattr(self, "_web_config", None) or {}
        running = bool(getattr(self, "_running", False))
        urls = list(getattr(self, "_web_urls", []))
        if not config.get("enabled"):
            text = ("Off. No network listener is opened unless this is "
                    "enabled.")
        elif not config.get("password_hash"):
            if running and urls:
                text = (f"Open access at {urls[0]} — no password. Anyone "
                        "on the LAN can control your devices.")
            elif running:
                text = ("Running without a password. Anyone on the LAN can "
                        "control your devices.")
            else:
                text = ("Configured without a password. When the service "
                        "starts, anyone on the LAN can control your devices.")
        elif running and urls:
            text = (f"Running at {urls[0]} — open that address on a phone "
                    "on the same network.")
        elif running:
            text = (f"Running on port {config.get('port')}, but no LAN "
                    "address was found.")
        elif urls:
            text = (f"Configured for {urls[0]}. Start the service to use it.")
        else:
            text = (f"Configured for port {config.get('port')}. Start the "
                    "service to use it.")
        self.web_note.set(text)

    def _save_web(self) -> None:
        config = webui.load_config()
        try:
            port = int(str(self.web_port.get()).strip()
                       or webui.DEFAULT_PORT)
        except ValueError:
            messagebox.showerror("Web settings",
                                 "The web port must be a number.",
                                 parent=self)
            return
        if not 1024 <= port <= 65535:
            messagebox.showerror(
                "Web settings", "Use a port between 1024 and 65535.",
                parent=self)
            return
        enabled = bool(self.web_var.get())
        require = bool(self.web_auth.get())
        # Keep the password exactly as typed; login sends the raw value too.
        password = self.web_password.get()
        was_open = (bool(self._web_config.get("enabled"))
                    and not self._web_config.get("password_hash"))
        if enabled and not require and not was_open:
            if not messagebox.askyesno(
                    "Open access",
                    "Without a password, anyone on the same network can "
                    "control your plugs and bulbs. Continue?", parent=self):
                return
        config["port"] = port
        config["enabled"] = enabled
        if require:
            if password:
                webui.set_password(config, password)
            elif enabled and not config.get("password_hash"):
                messagebox.showerror(
                    "Web settings",
                    "Enter a password, or turn off “Require a password” to "
                    "allow open access.", parent=self)
                return
        else:
            webui.set_password(config, "")
        try:
            webui.save_config(config)
        except (OSError, ValueError) as exc:
            messagebox.showerror(
                "Web settings", f"Could not save: {exc}", parent=self)
            return
        self._load_web()
        self.web_note.set(self.web_note.get() + "  Settings saved.")
        if not self._running:
            return
        owned = getattr(self.app, "_service_owned", False)
        if not (owned or service_autostart_enabled()):
            hint = ("systemctl --user restart plugbeacon.service"
                    if os.name != "nt"
                    else "restart its scheduled task or launcher")
            messagebox.showinfo(
                "Web settings",
                "Settings saved. This service is managed externally, so "
                "restart it with its usual service command, for example:\n\n"
                + hint,
                parent=self)
            return
        if messagebox.askyesno(
                "Restart the service?",
                "The web listener starts with the service. Restart it now "
                "to apply the new settings?", parent=self):
            self._run("restart")

    def _open_web(self) -> None:
        urls = list(getattr(self, "_web_urls", []))
        if not urls:
            config = getattr(self, "_web_config", None) or {}
            if config.get("enabled"):
                urls = [f"http://127.0.0.1:{config.get('port')}"]
        if not urls:
            messagebox.showinfo(
                "Web control",
                "Enable the web page and save first.", parent=self)
            return
        if not self._running:
            messagebox.showinfo(
                "Web control", "Start the service first.", parent=self)
            return
        webbrowser.open(urls[0])

    def _close(self) -> None:
        self._closed = True
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()


class SchedulesDialog(tk.Toplevel):
    """List and edit the weekly schedules used by the service."""

    def __init__(self, app: "PlugBeaconApp", mesh_unicast: int | None = None):
        super().__init__(app)
        self.app = app
        self.title("Schedules")
        self.transient(app)
        self.geometry("1040x470")
        self.minsize(820, 340)
        self._closed = False
        self._bulbs: list[dict] = []
        self._bulbs_loaded = False
        self._mesh_unicast = mesh_unicast
        self._retries_dialog = None
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.grab_set()
        self._refresh()
        if self._service_running():
            self._load_bulbs()

    # -- data ------------------------------------------------------------
    def _service_running(self) -> bool:
        info = self.app.service_manager.info()
        return bool(info and self.app.service_manager.ping(info, timeout=0.8)[0])

    def _load_bulbs(self) -> None:
        if self._bulbs_loaded or self._closed:
            return
        info = self.app.service_manager.info()
        if info is None:
            return

        def work():
            try:
                reply = service_client.mesh_devices(info)
            except Exception:
                reply = {}
            self.app.post(lambda: self._bulbs_ready(reply))

        threading.Thread(target=work, name="plugbeacon-schedule-bulbs",
                         daemon=True).start()

    def _bulbs_ready(self, reply: dict) -> None:
        self._bulbs = list(reply.get("devices") or [])
        self._bulbs_loaded = True
        self._refresh()

    def _bulb_name(self, target) -> str:
        try:
            unicast = parse_unicast(target)
        except ValueError:
            return str(target)
        for device in self._bulbs:
            if int(device.get("unicast") or 0) == unicast:
                return device.get("name") or f"0x{unicast:04x}"
        return f"0x{unicast:04x}"

    def _targets_text(self, schedule: Schedule) -> str:
        if schedule.kind != "mesh":
            return describe_targets(schedule.targets)
        if "*" in schedule.targets:
            return "all bulbs"
        names = [self._bulb_name(target) for target in schedule.targets]
        if len(names) == 1:
            return names[0]
        return f"{len(names)} bulbs"

    # -- layout ----------------------------------------------------------
    def _build(self) -> None:
        frame = ttk.Frame(self, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        hint = ttk.Label(
            frame, justify="left", wraplength=940, foreground="#555555",
            text=("Schedules are stored in schedules.json and run while the "
                  "background service is running.  Rules can switch Tuya "
                  "plugs or set mesh-bulb brightness, colour temperature, "
                  "and colour.  The service notices changes automatically; "
                  "use Service… to start it."))
        hint.grid(row=0, column=0, sticky="w")
        columns = ("state", "name", "type", "action", "time", "days",
                   "targets", "next")
        self.tree = ttk.Treeview(frame, columns=columns, show="headings",
                                 selectmode="browse")
        headings = {
            "state": ("On", 50, "center"),
            "name": ("Name", 170, "w"),
            "type": ("Type", 70, "center"),
            "action": ("Action", 110, "center"),
            "time": ("Time", 65, "center"),
            "days": ("Days", 150, "w"),
            "targets": ("Targets", 150, "w"),
            "next": ("Next run", 160, "w"),
        }
        for column, (text, width, anchor) in headings.items():
            self.tree.heading(column, text=text)
            self.tree.column(column, width=width, anchor=anchor,
                             stretch=column in ("name", "days", "targets"))
        self.tree.grid(row=1, column=0, sticky="nsew", pady=(10, 8))
        scroll = ttk.Scrollbar(frame, orient="vertical",
                               command=self.tree.yview)
        scroll.grid(row=1, column=1, sticky="ns", pady=(10, 8))
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<Double-1>", lambda _event: self._edit())

        buttons = ttk.Frame(frame)
        buttons.grid(row=2, column=0, columnspan=2, sticky="ew")
        ttk.Button(buttons, text="Add…", command=self._add).pack(side="left")
        ttk.Button(buttons, text="Edit…", command=self._edit).pack(
            side="left", padx=(6, 0))
        ttk.Button(buttons, text="Remove", command=self._remove).pack(
            side="left", padx=(6, 0))
        ttk.Button(buttons, text="Enable / disable",
                   command=self._toggle).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Run now",
                   command=self._run_now).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Refresh",
                   command=self._refresh).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Pending retries…",
                   command=self._open_retries).pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Close",
                   command=self._close).pack(side="right")
        frame.rowconfigure(1, weight=1)

    def _open_retries(self) -> None:
        """Show the retry monitor; retries cover plugs and mesh bulbs."""
        dialog = self._retries_dialog
        if dialog is not None:
            try:
                if dialog.winfo_exists():
                    dialog.lift()
                    dialog.focus_force()
                    dialog._refresh()
                    return
            except tk.TclError:
                pass
        self._retries_dialog = RetriesDialog(self.app, owner=self)

    def _refresh(self) -> None:
        if self._closed:
            return
        selected = self.tree.selection()
        selected_id = selected[0] if selected else None
        self.app.schedule_store.load()
        for item in self.tree.get_children():
            self.tree.delete(item)
        now = datetime.now(local_zone())
        for schedule in self.app.schedule_store.all():
            candidate = schedule.next_after(now)
            self.tree.insert(
                "", "end", iid=schedule.id,
                values=(
                    "yes" if schedule.enabled else "no",
                    schedule.name,
                    "Plug" if schedule.kind == "plug" else "Mesh",
                    schedule.describe_action(),
                    schedule.at,
                    format_days(schedule.days),
                    self._targets_text(schedule),
                    stamp(candidate) if candidate else "—",
                ))
        if selected_id and self.tree.exists(selected_id):
            self.tree.selection_set(selected_id)

    def _selected(self):
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("No selection", "Select a schedule first.",
                                parent=self)
            return None
        return self.app.schedule_store.get(selected[0])

    def _add(self) -> None:
        # Opening Schedules from a selected bulb only remembers that bulb as
        # a preset; it must not pop up a second window on its own.
        if self._mesh_unicast is not None:
            self._add_for_bulb()
            return
        # With no plugs saved, an Add… that opened on the plug tab would
        # show an empty list even when the mesh has bulbs.
        kind = "mesh" if not self.app.store.devices and self._bulbs else "plug"
        ScheduleEditDialog(self.app, self, None, default_kind=kind)

    def _add_for_bulb(self) -> None:
        if self._mesh_unicast is None or self._closed:
            return
        ScheduleEditDialog(self.app, self, None,
                           preset_unicast=self._mesh_unicast)

    def _edit(self) -> None:
        schedule = self._selected()
        if schedule is not None:
            ScheduleEditDialog(self.app, self, schedule)

    def _remove(self) -> None:
        schedule = self._selected()
        if schedule is None:
            return
        if not messagebox.askyesno(
                "Remove schedule",
                f"Remove “{schedule.name}” ({schedule.describe_action()} "
                f"{schedule.at})?", parent=self):
            return
        self.app.schedule_store.remove(schedule.id)
        self.app.log(f"Removed schedule “{schedule.name}”.")
        self._refresh()

    def _toggle(self) -> None:
        schedule = self._selected()
        if schedule is None:
            return
        self.app.schedule_store.set_enabled(schedule.id, not schedule.enabled)
        self._refresh()

    def _run_now(self) -> None:
        schedule = self._selected()
        if schedule is None:
            return
        if self.app._busy:
            messagebox.showinfo("Please wait",
                                "A radio command is still running.",
                                parent=self)
            return
        if schedule.kind == "mesh":
            self._run_mesh_now(schedule)
            return
        macs = target_macs(self.app.store, schedule.targets)
        if not macs:
            messagebox.showinfo("No devices",
                                "This schedule has no saved target devices.",
                                parent=self)
            return
        if not messagebox.askyesno(
                "Run schedule now",
                f"Send {schedule.describe_action()} to "
                f"{describe_targets(schedule.targets)} now?", parent=self):
            return
        self.grab_release()
        # _start_command() takes (kind, value) rows, not bare MAC strings.
        self.app._start_command([("plug", mac) for mac in macs],
                                schedule.plug_value)
        self._refresh()

    def _run_mesh_now(self, schedule: Schedule) -> None:
        info = self.app.service_manager.info()
        if info is None or not self.app.service_manager.ping(info,
                                                             timeout=1.0)[0]:
            messagebox.showinfo(
                "Service required",
                "Mesh schedules run in the background service.  Start it "
                "from Service… first.", parent=self)
            return
        if not messagebox.askyesno(
                "Run schedule now",
                f"Send {schedule.describe_action()} to "
                f"{self._targets_text(schedule)} now?", parent=self):
            return
        self.grab_release()
        self.app.begin_busy(
            f"Sending {schedule.describe_action()} to the mesh bulbs…")

        def work():
            try:
                action, value = schedule.scheduled_action()
                result = service_client.mesh_apply(
                    info, schedule.targets, action, value)
                error = ""
            except Exception as exc:
                result = None
                error = str(exc) or type(exc).__name__
            self.app.post(lambda: self._ran_mesh(schedule, result, error))

        threading.Thread(target=work, name="plugbeacon-schedule-run",
                         daemon=True).start()

    def _ran_mesh(self, schedule, result, error: str) -> None:
        self.app.end_busy()
        if self._closed:
            return
        try:
            self.grab_set()
        except tk.TclError:
            pass
        if error:
            messagebox.showerror("Mesh schedule failed", error, parent=self)
            return
        applied = int((result or {}).get("applied") or 0)
        failures = [item for item in (result or {}).get("results") or []
                    if not item.get("ok")]
        self.app.log(f"Ran “{schedule.name}”: {applied} bulb(s) updated.")
        if failures:
            messagebox.showwarning(
                "Some bulbs did not answer",
                "\n".join(f"{item.get('name') or '?'}: {item.get('error')}"
                          for item in failures), parent=self)
        self._refresh()

    def _close(self) -> None:
        self._closed = True
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()


class ScheduleEditDialog(tk.Toplevel):
    """Create or edit one weekly schedule."""

    _ACTION_LABELS = {
        "plug": (("ON", "on"), ("OFF", "off")),
        # Bulb brightness, colour temperature, and colour are configured with
        # the “Also set” checkboxes, not the main action list.
        "mesh": (("On", "on"), ("Off", "off")),
    }

    def __init__(self, app: "PlugBeaconApp", owner: SchedulesDialog,
                 schedule: Schedule | None,
                 preset_unicast: int | None = None,
                 default_kind: str | None = None):
        super().__init__(app)
        self.app = app
        self.owner = owner
        self.schedule = schedule
        self.preset_unicast = preset_unicast
        self.default_kind = default_kind
        self.title("Edit schedule" if schedule else "New schedule")
        self.transient(owner)
        self.resizable(False, False)
        self._target_values: list[str] = []
        self._day_vars: list[tk.BooleanVar] = []
        self._mesh_devices: list[dict] = list(owner._bulbs)
        self._mesh_loading = False
        self._last_primary_action = None
        # Older bulb schedules may still have a brightness/colour main action;
        # _load_extras() moves that into an “Also set” checkbox below.
        self._initial_action = schedule.action if schedule else "on"
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.grab_set()
        # The Schedules dialog loads the bulbs in the background, so Add… can
        # be pressed before that list arrives.  Fetch it here as well; the
        # hint under the target list then knows whether switching Type to
        # “Mesh bulb” will show anything.
        if not self._mesh_devices:
            self._load_mesh_devices()

    # -- data ------------------------------------------------------------
    def _service_info(self):
        info = self.app.service_manager.info()
        if info is None:
            return None
        if not self.app.service_manager.ping(info, timeout=1.0)[0]:
            return None
        return info

    def _load_mesh_devices(self) -> None:
        if self._mesh_loading:
            return
        info = self._service_info()
        if info is None:
            return
        self._mesh_loading = True

        def work():
            try:
                reply = service_client.mesh_devices(info)
            except Exception:
                reply = {}
            self.app.post(lambda: self._mesh_devices_ready(reply))

        threading.Thread(target=work, name="plugbeacon-schedule-bulbs",
                         daemon=True).start()

    def _mesh_devices_ready(self, reply: dict) -> None:
        self._mesh_loading = False
        if not self.winfo_exists():
            return
        if "devices" not in reply:
            # The service could not answer; keep the hint and allow another
            # attempt when the type is switched again.
            self._fill_devices()
            return
        self._mesh_devices = list(reply.get("devices") or [])
        self.owner._bulbs = list(self._mesh_devices)
        self.owner._bulbs_loaded = True
        self._fill_devices()

    def _current_action(self) -> str:
        label = self.action_var.get()
        for text, action in self._ACTION_LABELS[self.kind_var.get()]:
            if label == text:
                return action
        return self._ACTION_LABELS[self.kind_var.get()][0][1]

    def _action_label(self, action: str) -> str:
        for text, value in self._ACTION_LABELS[self.kind_var.get()]:
            if value == action:
                return text
        return self._ACTION_LABELS[self.kind_var.get()][0][0]

    # -- layout ----------------------------------------------------------
    def _build(self) -> None:
        frame = ttk.Frame(self, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Name:").grid(row=0, column=0, sticky="w")
        self.name_var = tk.StringVar(
            value=self.schedule.name if self.schedule else "")
        ttk.Entry(frame, textvariable=self.name_var, width=44).grid(
            row=0, column=1, columnspan=4, sticky="ew", padx=(6, 0))

        initial_kind = (self.schedule.kind if self.schedule else
                        ("mesh" if self.preset_unicast is not None else
                         self.default_kind or "plug"))
        self.kind_var = tk.StringVar(value=initial_kind)
        ttk.Label(frame, text="Device type:").grid(
            row=1, column=0, sticky="w", pady=(8, 0))
        kinds = ttk.Frame(frame)
        kinds.grid(row=1, column=1, columnspan=4, sticky="w",
                   padx=(6, 0), pady=(8, 0))
        ttk.Radiobutton(kinds, text="Tuya plug", value="plug",
                        variable=self.kind_var,
                        command=self._kind_changed).pack(side="left")
        ttk.Radiobutton(kinds, text="Mesh bulb", value="mesh",
                        variable=self.kind_var,
                        command=self._kind_changed).pack(
            side="left", padx=(12, 0))

        ttk.Label(frame, text="Action:").grid(row=2, column=0, sticky="nw",
                                              pady=(8, 0))
        self.action_var = tk.StringVar()
        action_frame = ttk.Frame(frame)
        action_frame.grid(row=2, column=1, sticky="w", padx=(6, 0),
                          pady=(8, 0))
        self.action_box = ttk.Combobox(
            action_frame, textvariable=self.action_var, state="readonly",
            width=18)
        self.action_box.grid(row=0, column=0, sticky="w")
        self.action_hint = ttk.Label(
            action_frame, text="", foreground="#777777", justify="left",
            wraplength=330)
        self.action_hint.grid(row=1, column=0, sticky="w", pady=(2, 0))
        ttk.Label(frame, text="Time:").grid(row=2, column=2, sticky="e",
                                            padx=(18, 0), pady=(8, 0))
        self.time_var = tk.StringVar(
            value=self.schedule.at if self.schedule else "20:00")
        ttk.Entry(frame, textvariable=self.time_var, width=8).grid(
            row=2, column=3, sticky="w", padx=(6, 0), pady=(8, 0))
        ttk.Label(frame, text="HH:MM (24-hour)",
                  foreground="#777777").grid(
            row=2, column=4, sticky="w", padx=(6, 0), pady=(8, 0))

        ttk.Label(frame, text="Days:").grid(row=3, column=0, sticky="nw",
                                            pady=(8, 0))
        days_frame = ttk.Frame(frame)
        days_frame.grid(row=3, column=1, columnspan=4, sticky="w",
                        padx=(6, 0), pady=(8, 0))
        chosen = set(self.schedule.days if self.schedule else range(7))
        for index, name in enumerate(DAY_NAMES):
            variable = tk.BooleanVar(value=index in chosen)
            self._day_vars.append(variable)
            ttk.Checkbutton(days_frame, text=name,
                            variable=variable).pack(side="left")
        presets = ttk.Frame(days_frame)
        presets.pack(side="left", padx=(12, 0))
        ttk.Button(presets, text="All",
                   command=lambda: self._set_days(range(7))).pack(side="left")
        ttk.Button(presets, text="Weekdays",
                   command=lambda: self._set_days(range(5))).pack(
            side="left", padx=(4, 0))
        ttk.Button(presets, text="Weekends",
                   command=lambda: self._set_days((5, 6))).pack(
            side="left", padx=(4, 0))

        ttk.Label(frame, text="Targets:").grid(row=4, column=0, sticky="nw",
                                               pady=(8, 0))
        target_frame = ttk.Frame(frame)
        target_frame.grid(row=4, column=1, columnspan=4, sticky="ew",
                          padx=(6, 0), pady=(8, 0))
        target_frame.columnconfigure(0, weight=1)
        self.target_mode = tk.StringVar(
            value="all"
            if not self.schedule or "*" in self.schedule.targets
            else "selected")
        self.all_target_button = ttk.Radiobutton(
            target_frame, text="All saved plugs",
            variable=self.target_mode, value="all",
            command=self._target_mode_changed)
        self.all_target_button.grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(target_frame, text="Selected:",
                        variable=self.target_mode, value="selected",
                        command=self._target_mode_changed).grid(
            row=1, column=0, sticky="w", pady=(4, 0))
        list_frame = ttk.Frame(target_frame)
        list_frame.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        list_frame.columnconfigure(0, weight=1)
        self.device_list = tk.Listbox(list_frame, selectmode="extended",
                                      height=5, exportselection=False)
        self.device_list.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(list_frame, orient="vertical",
                               command=self.device_list.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.device_list.configure(yscrollcommand=scroll.set)
        self.device_hint = ttk.Label(
            target_frame, text="", foreground="#777777", justify="left",
            wraplength=520)
        self.device_hint.grid(row=3, column=0, sticky="w", pady=(2, 0))
        self.kind_switch_button = ttk.Button(
            target_frame, text="", command=self._switch_kind)
        self.kind_switch_button.grid(row=4, column=0, sticky="w",
                                     pady=(4, 0))
        self.kind_switch_button.grid_remove()

        self.value_frame = ttk.LabelFrame(frame, text="Value", padding=8)
        self.value_frame.grid(row=5, column=0, columnspan=5, sticky="ew",
                              pady=(8, 0))
        self.value_frame.columnconfigure(0, weight=1)

        self.level_frame = ttk.Frame(self.value_frame)
        ttk.Label(self.level_frame, text="Brightness:").pack(side="left")
        self.level_var = tk.StringVar(
            value=str(self.schedule.value)
            if self.schedule and self.schedule.action == "level" else "20")
        ttk.Spinbox(self.level_frame, from_=0, to=100, width=6,
                    textvariable=self.level_var).pack(side="left", padx=(6, 2))
        ttk.Label(self.level_frame, text="%  (0 turns the bulb off)").pack(
            side="left")

        self.temp_frame = ttk.Frame(self.value_frame)
        ttk.Label(self.temp_frame, text="Colour temperature:").grid(
            row=0, column=0, sticky="w")
        self.temp_var = tk.StringVar(
            value=str(self.schedule.value)
            if self.schedule and self.schedule.action == "temperature"
            else "2700")
        ttk.Spinbox(self.temp_frame, from_=1000, to=10000, increment=100,
                    width=7, textvariable=self.temp_var).grid(
            row=0, column=1, sticky="w", padx=(6, 2))
        ttk.Label(self.temp_frame, text="K (1000–10000)").grid(
            row=0, column=2, sticky="w")
        temp_presets = ttk.Frame(self.temp_frame)
        temp_presets.grid(row=1, column=0, columnspan=3, sticky="w",
                          pady=(4, 0))
        ttk.Label(temp_presets, text="Presets:", foreground="#777777").pack(
            side="left")
        for label, kelvin in (("Warm 2700 K", 2700),
                              ("Neutral 4000 K", 4000),
                              ("Cool 6500 K", 6500)):
            ttk.Button(temp_presets, text=label,
                       command=lambda value=kelvin: self.temp_var.set(
                           str(value))).pack(side="left", padx=(4, 0))

        self.colour_frame = ttk.Frame(self.value_frame)
        ttk.Label(self.colour_frame, text="Colour:").grid(
            row=0, column=0, sticky="w")
        self.colour_var = tk.StringVar(
            value=str(self.schedule.value)
            if self.schedule and self.schedule.action == "colour"
            else "#ffcc88")
        self.colour_entry = ttk.Entry(self.colour_frame, width=10,
                                      textvariable=self.colour_var)
        self.colour_entry.grid(row=0, column=1, sticky="w", padx=(6, 4))
        self.colour_swatch = tk.Label(self.colour_frame, text="     ",
                                      relief="solid", borderwidth=1)
        self.colour_swatch.grid(row=0, column=2, sticky="w", padx=(0, 6))
        ttk.Button(self.colour_frame, text="Choose…",
                   command=self._choose_colour).grid(
            row=0, column=3, sticky="w", padx=(0, 6))
        ttk.Button(self.colour_frame, text="Preview",
                   command=self._update_swatch).grid(
            row=0, column=4, sticky="w")
        ttk.Label(self.colour_frame, text="#rrggbb").grid(
            row=0, column=5, sticky="w", padx=(6, 0))
        self.colour_entry.bind("<KeyRelease>",
                               lambda _event: self._update_swatch())
        colour_presets = ttk.Frame(self.colour_frame)
        colour_presets.grid(row=1, column=0, columnspan=6, sticky="w",
                            pady=(4, 0))
        ttk.Label(colour_presets, text="Presets:",
                  foreground="#777777").pack(side="left")
        for label, colour in (("Warm white", "#ffcc88"),
                              ("White", "#ffffff"),
                              ("Red", "#ff0000"),
                              ("Green", "#00ff00"),
                              ("Blue", "#0000ff"),
                              ("Purple", "#8000ff")):
            ttk.Button(colour_presets, text=label,
                       command=lambda value=colour: self._set_colour(
                           value)).pack(side="left", padx=(4, 0))

        self.extras_frame = ttk.LabelFrame(
            frame, text="Also set in the same run (optional)", padding=8)
        self.extras_frame.grid(row=6, column=0, columnspan=5, sticky="ew",
                               pady=(8, 0))
        self.extras_frame.columnconfigure(1, weight=1)

        self.extra_level_var = tk.BooleanVar(value=False)
        self.extra_level_check = ttk.Checkbutton(
            self.extras_frame, text="Brightness",
            variable=self.extra_level_var,
            command=self._sync_extra_states)
        self.extra_level_check.grid(row=0, column=0, sticky="w")
        self.extra_level_value = tk.StringVar(value="50")
        self.extra_level_box = ttk.Spinbox(
            self.extras_frame, from_=0, to=100, width=6,
            textvariable=self.extra_level_value)
        self.extra_level_box.grid(row=0, column=1, sticky="w", padx=(8, 2))
        ttk.Label(self.extras_frame, text="%").grid(
            row=0, column=2, sticky="w")

        self.extra_temp_var = tk.BooleanVar(value=False)
        self.extra_temp_check = ttk.Checkbutton(
            self.extras_frame, text="Colour temperature",
            variable=self.extra_temp_var,
            command=self._sync_extra_states)
        self.extra_temp_check.grid(row=1, column=0, sticky="w")
        self.extra_temp_value = tk.StringVar(value="2700")
        self.extra_temp_box = ttk.Spinbox(
            self.extras_frame, from_=1000, to=10000, increment=100,
            width=7, textvariable=self.extra_temp_value)
        self.extra_temp_box.grid(row=1, column=1, sticky="w", padx=(8, 2))
        ttk.Label(self.extras_frame, text="K").grid(
            row=1, column=2, sticky="w")

        self.extra_colour_var = tk.BooleanVar(value=False)
        self.extra_colour_check = ttk.Checkbutton(
            self.extras_frame, text="Colour",
            variable=self.extra_colour_var,
            command=self._sync_extra_states)
        self.extra_colour_check.grid(row=2, column=0, sticky="w")
        extra_colour_row = ttk.Frame(self.extras_frame)
        extra_colour_row.grid(row=2, column=1, columnspan=2, sticky="w",
                              padx=(8, 0))
        self.extra_colour_value = tk.StringVar(value="#ffcc88")
        self.extra_colour_entry = ttk.Entry(
            extra_colour_row, width=10,
            textvariable=self.extra_colour_value)
        self.extra_colour_entry.pack(side="left")
        self.extra_colour_swatch = tk.Label(
            extra_colour_row, text="     ", relief="solid", borderwidth=1)
        self.extra_colour_swatch.pack(side="left", padx=(4, 4))
        self.extra_colour_choose = ttk.Button(
            extra_colour_row, text="Choose…",
            command=self._choose_extra_colour)
        self.extra_colour_choose.pack(side="left")
        self.extra_colour_entry.bind(
            "<KeyRelease>", lambda _event: self._update_extra_swatch())
        ttk.Label(
            self.extras_frame,
            text="The main Action above runs first; checked extras run after "
                 "it.",
            foreground="#777777").grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))

        self.advanced = ttk.Frame(frame)
        self.advanced.grid(row=7, column=0, columnspan=5, sticky="w",
                           pady=(10, 0))
        self.repeats_label = ttk.Label(self.advanced, text="Frames:")
        self.repeats_label.pack(side="left")
        self.repeats_var = tk.StringVar(
            value=str(self.schedule.repeats if self.schedule else 6))
        self.repeats_box = ttk.Spinbox(
            self.advanced, from_=1, to=12, width=4,
            textvariable=self.repeats_var)
        self.repeats_box.pack(side="left", padx=(4, 14))
        self.hold_label = ttk.Label(self.advanced, text="Hold:")
        self.hold_label.pack(side="left")
        self.hold_var = tk.StringVar(
            value=str(self.schedule.hold if self.schedule else 0.4))
        self.hold_box = ttk.Spinbox(
            self.advanced, from_=0.1, to=2.0, increment=0.1, width=5,
            textvariable=self.hold_var)
        self.hold_box.pack(side="left", padx=(4, 2))
        ttk.Label(self.advanced, text="s   Grace:").pack(side="left")
        self.grace_var = tk.StringVar(
            value=str(self.schedule.grace_minutes if self.schedule else 30))
        ttk.Spinbox(self.advanced, from_=0, to=1440, width=6,
                    textvariable=self.grace_var).pack(side="left", padx=(4, 2))
        ttk.Label(self.advanced, text="min late").pack(side="left")
        self.enabled_var = tk.BooleanVar(
            value=self.schedule.enabled if self.schedule else True)
        ttk.Checkbutton(self.advanced, text="Enabled",
                        variable=self.enabled_var).pack(side="left",
                                                        padx=(18, 0))

        buttons = ttk.Frame(frame)
        buttons.grid(row=8, column=0, columnspan=5, sticky="ew",
                     pady=(12, 0))
        ttk.Button(buttons, text="Save", command=self._save).pack(side="left")
        ttk.Button(buttons, text="Cancel", command=self._close).pack(
            side="left", padx=(6, 0))

        self._load_extras()
        self._kind_changed(first=True)

    # -- state -----------------------------------------------------------
    def _kind_changed(self, first: bool = False) -> None:
        kind = self.kind_var.get()
        labels = [label for label, _action in self._ACTION_LABELS[kind]]
        self.action_box.configure(values=labels)
        self.action_hint.configure(
            text=("Choose On or Off; “Also set” changes brightness, colour, "
                  "or colour temperature without changing power."
                  if kind == "mesh" else
                  "Choose “Mesh bulb” above to schedule a bulb."))
        wanted = (self._initial_action if first else
                  self.schedule.action if self.schedule else None)
        valid = [action for _label, action in self._ACTION_LABELS[kind]]
        if wanted in valid:
            self.action_var.set(self._action_label(wanted))
        elif self.action_var.get() not in labels:
            self.action_var.set(labels[0])
        self.action_box.bind("<<ComboboxSelected>>",
                             lambda _event: self._sync_value_widgets())
        if kind == "mesh" and not self._mesh_devices and self.owner._bulbs:
            # The Schedules dialog may have finished loading while this
            # editor was open on the plug tab.
            self._mesh_devices = list(self.owner._bulbs)
        self._fill_devices()
        self._sync_value_widgets()
        if kind == "mesh" and not self._mesh_devices:
            self._load_mesh_devices()
        if kind == "plug":
            self.repeats_label.pack(side="left")
            self.repeats_box.pack(side="left", padx=(4, 14))
            self.hold_label.pack(side="left")
            self.hold_box.pack(side="left", padx=(4, 2))
        else:
            self.repeats_label.pack_forget()
            self.repeats_box.pack_forget()
            self.hold_label.pack_forget()
            self.hold_box.pack_forget()

    def _sync_value_widgets(self) -> None:
        action = self._current_action()
        previous = self._last_primary_action
        if (self.kind_var.get() == "mesh"
                and previous in ("level", "temperature", "colour")
                and action in ("level", "temperature", "colour")
                and previous != action):
            # Keep the old main setting as an extra when the user changes
            # the main action, so a combined rule does not silently lose it.
            if previous == "level":
                self.extra_level_var.set(True)
                self.extra_level_value.set(self.level_var.get())
            elif previous == "temperature":
                self.extra_temp_var.set(True)
                self.extra_temp_value.set(self.temp_var.get())
            elif previous == "colour":
                self.extra_colour_var.set(True)
                self.extra_colour_value.set(self.colour_var.get())
        if previous not in (None, action):
            # If the user promotes an “Also set” item to the main action,
            # keep the value they already entered for it.
            if action == "level" and self.extra_level_var.get():
                self.level_var.set(self.extra_level_value.get())
            elif action == "temperature" and self.extra_temp_var.get():
                self.temp_var.set(self.extra_temp_value.get())
            elif action == "colour" and self.extra_colour_var.get():
                self._set_colour(self.extra_colour_value.get())
        self._last_primary_action = action
        if hasattr(self, "extras_frame"):
            self._sync_extra_states()
        if self.kind_var.get() != "mesh" or action not in (
                "level", "temperature", "colour"):
            self.value_frame.grid_remove()
            return
        self.value_frame.grid()
        for child in (self.level_frame, self.temp_frame, self.colour_frame):
            child.pack_forget()
        selected = {"level": self.level_frame,
                    "temperature": self.temp_frame,
                    "colour": self.colour_frame}[action]
        selected.pack(anchor="w")
        if action == "colour":
            self._update_swatch()

    def _load_extras(self) -> None:
        """Populate the “Also set” controls from a saved bulb schedule."""
        if not self.schedule or self.schedule.kind != "mesh":
            return
        steps = list(self.schedule.steps or [])
        if steps:
            primary, extras = steps[0], steps[1:]
        else:  # pragma: no cover - mesh schedules always have a primary step
            primary = {"action": self.schedule.action,
                       "value": self.schedule.value}
            extras = []
        if primary.get("action") in ("level", "temperature", "colour"):
            # Older schedules used a deeper setting as the main action; keep
            # its value as an “Also set” option so saving does not lose it.
            self._set_extra(primary.get("action"), primary.get("value"))
        for step in extras:
            self._set_extra(step.get("action"), step.get("value"))
        self._update_extra_swatch()

    def _set_extra(self, action, value) -> None:
        if action == "level":
            self.extra_level_var.set(True)
            self.extra_level_value.set(str(value))
        elif action == "temperature":
            self.extra_temp_var.set(True)
            self.extra_temp_value.set(str(value))
        elif action == "colour":
            self.extra_colour_var.set(True)
            self.extra_colour_value.set(str(value))

    def _sync_extra_states(self) -> None:
        """Show extras for bulbs and disable the one used as the main action."""
        if not hasattr(self, "extras_frame"):
            return
        if self.kind_var.get() != "mesh":
            self.extras_frame.grid_remove()
            return
        self.extras_frame.grid()
        primary = self._current_action()
        self.extras_frame.configure(
            text="Also set in the same run (optional)")
        rows = (
            ("level", self.extra_level_check, self.extra_level_var,
             (self.extra_level_box,)),
            ("temperature", self.extra_temp_check, self.extra_temp_var,
             (self.extra_temp_box,)),
            ("colour", self.extra_colour_check, self.extra_colour_var,
             (self.extra_colour_entry, self.extra_colour_choose)),
        )
        for action, check, variable, widgets in rows:
            disabled = action == primary
            check.configure(state="disabled" if disabled else "normal")
            state = ("normal" if variable.get() and not disabled
                     else "disabled")
            for widget in widgets:
                widget.configure(state=state)
        self._update_extra_swatch()

    def _choose_extra_colour(self) -> None:
        initial = self.extra_colour_value.get().strip()
        if not _is_hex_colour(initial):
            initial = "#ffcc88"
        _rgb, chosen = colorchooser.askcolor(
            color=initial, parent=self, title="Choose additional bulb colour")
        if chosen:
            self.extra_colour_value.set(chosen.lower())
            self._update_extra_swatch()

    def _update_extra_swatch(self) -> None:
        value = self.extra_colour_value.get().strip()
        self.extra_colour_swatch.configure(
            bg=value if _is_hex_colour(value) else "#d9d9d9")

    def _set_colour(self, value: str) -> None:
        self.colour_var.set(str(value))
        self._update_swatch()

    def _choose_colour(self) -> None:
        initial = self.colour_var.get().strip()
        if not _is_hex_colour(initial):
            initial = "#ffcc88"
        _rgb, chosen = colorchooser.askcolor(
            color=initial, parent=self, title="Choose bulb colour")
        if chosen:
            self._set_colour(chosen.lower())

    def _update_swatch(self) -> None:
        value = self.colour_var.get().strip()
        if _is_hex_colour(value):
            self.colour_swatch.configure(bg=value)
        else:
            self.colour_swatch.configure(bg="#d9d9d9")

    def _set_days(self, values) -> None:
        chosen = set(values)
        for index, variable in enumerate(self._day_vars):
            variable.set(index in chosen)

    def _switch_kind(self) -> None:
        other = getattr(self, "_other_kind", None)
        if other is None:
            other = "mesh" if self.kind_var.get() == "plug" else "plug"
        self.kind_var.set(other)
        self._kind_changed()

    def _fill_devices(self) -> None:
        kind = self.kind_var.get()
        # A Tk listbox ignores insert/delete while it is disabled, and
        # _target_mode_changed() disables it for “All”.  Re-enable it while
        # rebuilding, or switching the device type would leave the previous
        # kind's rows on screen (plugs when Mesh bulb is chosen).
        self.device_list.configure(state="normal")
        self.device_list.delete(0, "end")
        self._target_values = []
        wanted = set()
        if self.schedule is not None and self.schedule.kind == kind:
            wanted = {target for target in self.schedule.targets
                      if target != "*"}
        elif kind == "mesh" and self.preset_unicast is not None:
            wanted = {f"0x{int(self.preset_unicast):04x}"}

        self.all_target_button.configure(
            text="All saved plugs" if kind == "plug" else "All mesh bulbs")
        other = None
        if kind == "plug":
            for device in sorted(self.app.store.devices.values(),
                                 key=lambda item: item.name.lower()):
                self._target_values.append(device.mac)
                self.device_list.insert(
                    "end", f"{device.name}  ({device.display_mac})")
            if not self._target_values:
                hint = "No saved plugs yet; pair one in the main window."
            elif self._mesh_devices:
                hint = ("These are Tuya plugs.  Switch the device type above "
                        "to target a mesh bulb.")
            else:
                hint = ""
            if self._mesh_devices:
                other = ("mesh", f"Show mesh bulbs "
                                 f"({len(self._mesh_devices)})")
            elif self.app.service_manager.info() is not None:
                other = ("mesh", "Show mesh bulbs")
        else:
            for device in sorted(self._mesh_devices,
                                 key=lambda item: int(item.get("unicast") or 0)):
                unicast = int(device.get("unicast") or 0)
                self._target_values.append(f"0x{unicast:04x}")
                self.device_list.insert(
                    "end", f"{device.get('name') or 'Bulb'}  "
                           f"(0x{unicast:04x})")
            if self._target_values:
                hint = ""
            elif self._service_info() is not None:
                hint = "No bulbs in the mesh yet; use Bulbs… → Add bulb."
            else:
                hint = ("Start the background service to list mesh bulbs. "
                        "“All” still works and applies to every bulb.")
            plugs = len(self.app.store.devices)
            if plugs:
                other = ("plug", f"Show Tuya plugs ({plugs})")

        self.device_hint.configure(text=hint)
        if other is None:
            self._other_kind = None
            self.kind_switch_button.grid_remove()
        else:
            self._other_kind = other[0]
            self.kind_switch_button.configure(text=other[1])
            self.kind_switch_button.grid()

        chosen = [index for index, value in enumerate(self._target_values)
                  if value in wanted]
        for index in chosen:
            self.device_list.selection_set(index)
        if chosen:
            self.target_mode.set("selected")
        elif kind == "mesh" and self.preset_unicast is not None:
            self.target_mode.set("all")
        self._target_mode_changed()

    def _target_mode_changed(self) -> None:
        state = "normal" if self.target_mode.get() == "selected" else "disabled"
        self.device_list.configure(state=state)

    # -- save ------------------------------------------------------------
    def _save(self) -> None:
        days = [index for index, variable in enumerate(self._day_vars)
                if variable.get()]
        if not days:
            messagebox.showerror("No days", "Select at least one day.",
                                 parent=self)
            return
        kind = self.kind_var.get()
        action = self._current_action()
        if self.target_mode.get() == "all":
            targets = ["*"]
        else:
            targets = [self._target_values[index]
                       for index in self.device_list.curselection()]
            if (not targets and self.schedule is not None
                    and self.schedule.kind == kind
                    and self.schedule.targets != ["*"]):
                # The bulb list could not be loaded (service stopped); keep
                # the addresses this schedule already had instead of
                # silently dropping or widening them.
                targets = list(self.schedule.targets)
            if not targets:
                messagebox.showerror(
                    "No targets",
                    "Select at least one device, or choose “All”.",
                    parent=self)
                return
        value = None
        steps = None
        if kind == "mesh":
            if action == "level":
                value = self.level_var.get()
            elif action == "temperature":
                value = self.temp_var.get()
            elif action == "colour":
                value = self.colour_var.get().strip()
            steps = [{"action": action, "value": value}]
            if self.extra_level_var.get() and action != "level":
                steps.append({"action": "level",
                              "value": self.extra_level_value.get()})
            if self.extra_temp_var.get() and action != "temperature":
                steps.append({"action": "temperature",
                              "value": self.extra_temp_value.get()})
            if self.extra_colour_var.get() and action != "colour":
                steps.append({"action": "colour",
                              "value": self.extra_colour_value.get().strip()})
            if len(steps) == 1:
                steps = None
        try:
            schedule = Schedule(
                id=self.schedule.id if self.schedule else None,
                name=self.name_var.get().strip() or
                f"{self._action_label(action)} at {self.time_var.get()}",
                kind=kind,
                action=action,
                value=value,
                steps=steps,
                at=self.time_var.get().strip(),
                days=days,
                targets=targets,
                enabled=self.enabled_var.get(),
                repeats=int(self.repeats_var.get()),
                hold=float(self.hold_var.get()),
                grace_minutes=int(self.grace_var.get()),
            )
        except (TypeError, ValueError) as exc:
            messagebox.showerror("Invalid schedule", str(exc), parent=self)
            return
        self.app.schedule_store.upsert(schedule)
        target_text = ("all bulbs" if kind == "mesh" and "*" in targets
                       else describe_targets(targets))
        self.app.log(
            f"Saved schedule “{schedule.name}”: {schedule.describe_action()} "
            f"at {schedule.at} on {format_days(schedule.days)} for "
            f"{target_text}.")
        self.owner._refresh()
        self._close()

    def _close(self) -> None:
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()


class PairDialog(tk.Toplevel):
    """Provision a new plug, or register one that still uses its factory key."""

    def __init__(self, app: "PlugBeaconApp"):
        super().__init__(app)
        self.app = app
        self.title("Pair a new device")
        self.transient(app)
        self.resizable(True, False)
        self._worker: threading.Thread | None = None
        self._closed = False
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(300, self._poll)
        self.grab_set()

    def _build(self) -> None:
        frame = ttk.Frame(self, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        instructions = ttk.Label(
            frame,
            justify="left",
            wraplength=560,
            text=(
                "1. Put the plug into pairing mode: hold its power button for\n"
                "   5–10 seconds until the LED blinks. If nothing happens, switch\n"
                "   it on for ~3s / off for ~1s five times, then leave it on.\n"
                "2. Select the blinking device below (or leave the MAC empty and\n"
                "   let the app detect it), then choose “Provision”."
            ),
        )
        instructions.grid(row=0, column=0, columnspan=2, sticky="w")

        ttk.Label(frame, text="Nearby devices:").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(12, 2))
        nearby_frame = ttk.Frame(frame)
        nearby_frame.grid(row=2, column=0, columnspan=2, sticky="ew")
        nearby_frame.columnconfigure(0, weight=1)
        self.nearby = ttk.Treeview(
            nearby_frame, columns=("mac", "state", "rssi"),
            show="headings", height=4, selectmode="browse")
        self.nearby.heading("mac", text="MAC")
        self.nearby.heading("state", text="State")
        self.nearby.heading("rssi", text="RSSI")
        self.nearby.column("mac", width=170, anchor="w")
        self.nearby.column("state", width=140, anchor="w")
        self.nearby.column("rssi", width=80, anchor="e")
        self.nearby.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(
            nearby_frame, orient="vertical", command=self.nearby.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.nearby.configure(yscrollcommand=scroll.set)
        self.nearby.bind("<<TreeviewSelect>>", self._pick_nearby)
        self.nearby.tag_configure("pairing", background="#fff4d6")
        self.nearby.tag_configure("stale", foreground="#888888")

        ttk.Label(frame, text="MAC address:").grid(
            row=3, column=0, sticky="w", pady=(12, 0))
        self.mac_var = tk.StringVar()
        self.mac_entry = ttk.Entry(frame, textvariable=self.mac_var, width=24)
        self.mac_entry.grid(row=3, column=1, sticky="w", pady=(12, 0))

        ttk.Label(frame, text="Name:").grid(
            row=4, column=0, sticky="w", pady=(6, 0))
        self.name_var = tk.StringVar()
        self.name_entry = ttk.Entry(frame, textvariable=self.name_var, width=34)
        self.name_entry.grid(row=4, column=1, sticky="ew", pady=(6, 0))

        progress_text = ("Waiting for you to put a plug in pairing mode…"
                         if self.app.can_send else self.app.radio_message)
        self.progress = ttk.Label(
            frame, text=progress_text, foreground="#555555")
        self.progress.grid(row=5, column=0, columnspan=2, sticky="w", pady=(12, 4))

        buttons = ttk.Frame(frame)
        buttons.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.provision_button = ttk.Button(
            buttons, text="Provision", command=self._provision)
        self.provision_button.pack(side="left")
        self.factory_button = ttk.Button(
            buttons, text="Save with factory key",
            command=self._save_factory)
        self.factory_button.pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Close", command=self._close).pack(
            side="right")
        self._inputs = [
            self.mac_entry, self.name_entry,
            self.provision_button, self.factory_button,
        ]
        if not self.app.can_send:
            self.provision_button.configure(state="disabled")

    # -- live nearby list -------------------------------------------------
    def _poll(self) -> None:
        if self._closed:
            return
        now = time.time()
        saved = set(self.app.store.devices)
        adverts = sorted(
            (advert for advert in self.app.scanner.snapshot(max_age=15.0)
             if advert.mac not in saved),
            key=lambda a: (not a.pairing, a.mac))
        existing = set(self.nearby.get_children())
        wanted = set()
        for advert in adverts:
            wanted.add(advert.mac)
            age = now - advert.seen
            state = _status_text(advert, age)
            values = (format_mac(advert.mac), state,
                      f"{advert.rssi} dBm" if age <= STALE_AFTER else "")
            tags = ("pairing",) if advert.pairing and age <= STALE_AFTER else ()
            if advert.mac in existing:
                self.nearby.item(advert.mac, values=values, tags=tags)
            else:
                self.nearby.insert("", "end", iid=advert.mac,
                                   values=values, tags=tags)
        for iid in existing - wanted:
            self.nearby.delete(iid)
        self.after(400, self._poll)

    def _pick_nearby(self, _event=None) -> None:
        selection = self.nearby.selection()
        if not selection:
            return
        mac = selection[0]
        self.mac_var.set(format_mac(mac))
        if not self.name_var.get().strip():
            self.name_var.set(f"Plug {mac[-4:].upper()}")

    # -- actions ----------------------------------------------------------
    def _read_inputs(self) -> tuple[str | None, str] | None:
        text = self.mac_var.get().strip()
        mac = None
        if text:
            try:
                mac = normalize_mac(text)
            except ValueError:
                messagebox.showerror(
                    "Invalid MAC",
                    "Enter a MAC address such as DC:23:4F:4E:BF:05.",
                    parent=self)
                return None
        name = self.name_var.get().strip()
        return mac, name

    def _set_running(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        for widget in self._inputs:
            widget.configure(state=state)
        if not running and not self.app.can_send:
            self.provision_button.configure(state="disabled")

    def _provision(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        if not self.app.radio_ok:
            messagebox.showerror("Bluetooth unavailable",
                                 self.app.radio_message, parent=self)
            return
        if not self.app.can_send:
            messagebox.showerror("Sending unavailable",
                                 self.app.radio_message, parent=self)
            return
        inputs = self._read_inputs()
        if inputs is None:
            return
        mac, name = inputs
        saved = self.app.store.get(mac) if mac is not None else None
        if saved is not None:
            if not messagebox.askyesno(
                    "Device already saved",
                    f"{format_mac(mac)} is already saved as "
                    f"“{saved.name}”.\n\n"
                    "Provision it again and replace its key?  Only do this if "
                    "the plug was factory reset and no longer works.",
                    parent=self):
                return
        repeats, hold = self.app.settings()
        if repeats is None:
            return
        self._set_running(True)
        self.progress.configure(text="Provisioning…")
        self.app.begin_busy("Pairing a new device…")
        self._worker = threading.Thread(
            target=self._provision_worker,
            args=(mac, name, repeats, hold), daemon=True)
        self._worker.start()

    def _provision_worker(self, mac, name, repeats, hold) -> None:
        log = self.app.log
        try:
            if mac is None:
                log("Pair: waiting for a plug in pairing mode (up to 180s)…")
                advert = self.app.scanner.wait_for(
                    lambda a: (a.pairing
                               and self.app.store.get(a.mac) is None),
                    timeout=PROVISION_WAIT)
                if advert is None:
                    raise TransportError(
                        "no new plug entered pairing mode; nothing was "
                        "changed")
                mac = advert.mac
                log(f"Pair: detected {format_mac(mac)} "
                    f"(rssi {advert.rssi} dBm)")
            else:
                log(f"Pair: waiting for {format_mac(mac)} to blink…")
                advert = self.app.scanner.wait_for(
                    lambda a: a.mac == mac and a.pairing,
                    timeout=PROVISION_WAIT)
                if advert is None:
                    raise TransportError(
                        f"{format_mac(mac)} never reported pairing mode")
                log(f"Pair: pairing blink seen (rssi {advert.rssi} dBm)")

            key = secrets.token_bytes(16)
            hybrid = key[:9] + PAIR_KEY[9:]
            first = encode(TARGET, 2, 0, key[:9], PAIR_KEY)
            second = encode(
                TARGET, 2, 1,
                key[9:] + b"\x00" + bytes([crc(key)]),
                hybrid,
            )
            sent_at = time.time()
            log(f"Pair: uploading key, part 1/2 ({repeats} frames)…")
            for _ in range(repeats):
                self.app.transport.send(first, hold=hold)
            log(f"Pair: uploading key, part 2/2 ({repeats} frames)…")
            for _ in range(repeats):
                self.app.transport.send(second, hold=hold)

            log("Pair: waiting for the plug to acknowledge the new key…")
            acknowledged = self.app.scanner.wait_for(
                lambda a: (a.mac == mac and a.ready and a.seen >= sent_at),
                timeout=PROVISION_VERIFY)
            if acknowledged is None:
                raise TransportError(
                    "no acknowledgement. The plug may have missed a frame; "
                    "put it back into pairing mode and try again. "
                    "Nothing was saved.")
            talk_name = name or f"Plug {mac[-4:].upper()}"
            device = self.app.store.upsert(
                mac, talk_name, key, sequence=time_sequence())
            log(f"Pair: success — {device.name} ({device.display_mac}) "
                f"key {key[:4].hex()}…")
            self.app.post(lambda: self._finish(True, talk_name))
        except Exception as exc:
            message = str(exc)
            log(f"Pair: failed — {message}")
            self.app.post(lambda: self._finish(False, message))
        finally:
            self.app.post(self.app.end_busy)

    def _finish(self, success: bool, detail: str) -> None:
        if self._closed:
            return
        self._set_running(False)
        self.progress.configure(
            text=("Pairing complete." if success else short_error(detail)),
            foreground="#1a7f37" if success else "#b00020")
        if success:
            messagebox.showinfo(
                "Device paired",
                f"{detail} is ready to use.\n\nThe device key is stored in "
                f"{self.app.store.path}.",
                parent=self)
            self._close()

    def _save_factory(self) -> None:
        inputs = self._read_inputs()
        if inputs is None:
            return
        mac, name = inputs
        if mac is None:
            messagebox.showerror(
                "MAC required",
                "Select a nearby device or type its MAC address first.\n\n"
                "This option is for a plug that still uses its factory key; "
                "it cannot provision a new key.",
                parent=self)
            return
        device = self.app.store.upsert(
            mac, name or f"Plug {mac[-4:].upper()}", PAIR_KEY,
            sequence=time_sequence())
        self.app.log(
            f"Saved {device.name} ({device.display_mac}) with the factory key "
            "— no key was sent to the plug.")
        self._close()

    def _close(self) -> None:
        self._closed = True
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()


class BulbsDialog(tk.Toplevel):
    """Advanced controls for the Bluetooth SIG Mesh bulbs.

    The main window lists plugs and bulbs together and handles power,
    renaming, forgetting, add, import, and export.  This window is the
    bulb-specific panel: status, brightness, colour temperature, colour,
    and the mesh controller address.
    """

    POLL_MS = 8000

    def __init__(self, app: "PlugBeaconApp", unicast: int | None = None):
        super().__init__(app)
        self.app = app
        self.title("Bulb controls")
        self.transient(app)
        self.geometry("660x600")
        self.minsize(600, 540)
        self._closed = False
        self._busy = False
        self._service_busy = False
        self._service_ready = app.is_service_mode()
        self._devices: list[dict] = []
        self._last_status: dict = {}
        self._mesh_info: dict = {}
        self._pending_select = (int(unicast) if unicast is not None
                                else None)
        self._poll_id = None
        self._retries_dialog = None
        self._controls: list[tk.Widget] = []
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._sync_service_ui()
        if self._service_ready:
            self.after(150, self._refresh)
        self._poll_id = self.after(self.POLL_MS, self._poll)

    # -- layout ----------------------------------------------------------
    def _build(self) -> None:
        root = ttk.Frame(self, padding=12)
        root.grid(row=0, column=0, sticky="nsew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        root.columnconfigure(0, weight=1)

        ttk.Label(root, text="Bluetooth Mesh bulbs",
                  font=("TkDefaultFont", 14, "bold")).grid(
            row=0, column=0, sticky="w")
        self.mesh_label = ttk.Label(root, text="", foreground="#555555")
        self.mesh_label.grid(row=1, column=0, sticky="w", pady=(2, 8))

        service = ttk.Frame(root)
        service.grid(row=2, column=0, sticky="ew")
        service.columnconfigure(1, weight=1)
        self.service_button = ttk.Button(
            service, text="Start service", command=self._start_service)
        self.service_button.grid(row=0, column=0, sticky="w")
        self.service_hint = ttk.Label(
            service, text="", foreground="#555555", justify="left",
            wraplength=320)
        self.service_hint.grid(row=0, column=1, sticky="w", padx=(8, 0))
        self.controller_button = ttk.Button(
            service, text="Controller…",
            command=self._change_controller)
        self.controller_button.grid(row=0, column=2, sticky="e",
                                    padx=(8, 0))
        self._controls.append(self.controller_button)

        picker = ttk.Frame(root)
        picker.grid(row=3, column=0, sticky="ew", pady=(12, 4))
        picker.columnconfigure(0, weight=1)
        ttk.Label(picker, text="Bulb:").grid(row=0, column=0, sticky="w")
        self.device_var = tk.StringVar()
        self.device_box = ttk.Combobox(
            picker, textvariable=self.device_var, state="readonly")
        self.device_box.grid(row=1, column=0, sticky="ew")
        self.device_box.bind("<<ComboboxSelected>>",
                             lambda _event: self._do_status())
        self.refresh_button = ttk.Button(
            picker, text="Refresh", command=self._refresh)
        self.refresh_button.grid(row=1, column=1, padx=(6, 0))
        self.retries_button = ttk.Button(
            picker, text="Pending retries…", command=self._open_retries)
        self.retries_button.grid(row=1, column=2, padx=(6, 0))
        self._controls.extend(
            [self.device_box, self.refresh_button, self.retries_button])

        self.status_label = ttk.Label(
            root, text="No bulb selected.", font=("TkDefaultFont", 12, "bold"))
        self.status_label.grid(row=4, column=0, sticky="w", pady=(10, 6))

        power = ttk.Frame(root)
        power.grid(row=5, column=0, sticky="w")
        self.on_button = ttk.Button(
            power, text="On", command=lambda: self._control("power", True))
        self.on_button.pack(side="left")
        self.off_button = ttk.Button(
            power, text="Off", command=lambda: self._control("power", False))
        self.off_button.pack(side="left", padx=(6, 0))
        self.status_button = ttk.Button(
            power, text="Read status", command=self._do_status)
        self.status_button.pack(side="left", padx=(16, 0))
        self._controls.extend(
            [self.on_button, self.off_button, self.status_button])

        brightness = ttk.LabelFrame(root, text="Brightness", padding=8)
        brightness.grid(row=6, column=0, sticky="ew", pady=(8, 0))
        brightness.columnconfigure(0, weight=1)
        self.level_var = tk.DoubleVar(value=100)
        self.level_scale = ttk.Scale(
            brightness, from_=0, to=100, variable=self.level_var,
            command=lambda value: self.level_value.configure(
                text=f"{round(float(value))}%"))
        self.level_scale.grid(row=0, column=0, sticky="ew")
        self.level_value = ttk.Label(brightness, text="100%", width=5)
        self.level_value.grid(row=0, column=1, sticky="e")
        self.level_button = ttk.Button(
            brightness, text="Set",
            command=lambda: self._control(
                "level", round(self.level_var.get())))
        self.level_button.grid(row=0, column=2, padx=(8, 0))
        self._controls.extend(
            [self.level_scale, self.level_button])

        temperature = ttk.LabelFrame(
            root, text="Colour temperature (Kelvin)", padding=8)
        temperature.grid(row=7, column=0, sticky="ew", pady=(8, 0))
        temperature.columnconfigure(0, weight=1)
        self.temp_var = tk.DoubleVar(value=2700)
        self.temp_scale = ttk.Scale(
            temperature, from_=2000, to=6500, variable=self.temp_var,
            command=lambda value: self.temp_value.configure(
                text=f"{round(float(value))} K"))
        self.temp_scale.grid(row=0, column=0, sticky="ew")
        self.temp_value = ttk.Label(temperature, text="2700 K", width=7)
        self.temp_value.grid(row=0, column=1, sticky="e")
        self.temp_button = ttk.Button(
            temperature, text="Set",
            command=lambda: self._control(
                "temperature", round(self.temp_var.get())))
        self.temp_button.grid(row=0, column=2, padx=(8, 0))
        self._controls.extend([self.temp_scale, self.temp_button])

        colour = ttk.LabelFrame(root, text="Colour", padding=8)
        colour.grid(row=8, column=0, sticky="ew", pady=(8, 0))
        colour.columnconfigure(0, weight=1)
        self.colour_var = tk.StringVar(value="#ffcc88")
        self.colour_entry = ttk.Entry(colour, textvariable=self.colour_var)
        self.colour_entry.grid(row=0, column=0, sticky="ew")
        self.colour_button = ttk.Button(
            colour, text="Set",
            command=lambda: self._control(
                "colour", self.colour_var.get().strip()))
        self.colour_button.grid(row=0, column=1, padx=(8, 0))
        presets = ttk.Frame(colour)
        presets.grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
        for label, action, value in (
                ("Warm white", "temperature", 2700),
                ("White", "temperature", 4000),
                ("Red", "colour", "#ff0000"),
                ("Green", "colour", "#00ff00"),
                ("Blue", "colour", "#0000ff"),
                ("Purple", "colour", "#8000ff")):
            ttk.Button(presets, text=label,
                       command=lambda a=action, v=value: self._control(a, v)
                       ).pack(side="left", padx=(0, 4))
        self._controls.extend([self.colour_entry, self.colour_button])

        self.hint_var = tk.StringVar(
            value="Mesh control needs the background service, which owns the "
                  "radio and the mesh keys.  Add, import, and export devices "
                  "from the main PlugBeacon window.")
        ttk.Label(root, textvariable=self.hint_var, foreground="#555555",
                  justify="left", wraplength=590).grid(
            row=9, column=0, sticky="w", pady=(10, 0))

    # -- service plumbing ------------------------------------------------
    def _sync_service_ui(self) -> None:
        if self.app.is_service_mode():
            self._service_ready = True
        if self._service_ready:
            endpoint = self.app.service_manager.endpoint(
                self.app.service_manager.info())
            self.service_button.configure(text="Service running",
                                          state="disabled")
            self.service_hint.configure(
                text=f"Connected to the background service at {endpoint}.")
        else:
            self.service_button.configure(text="Start service",
                                          state=("disabled"
                                                 if self._service_busy
                                                 else "normal"))
            self.service_hint.configure(
                text="The service is not running. Start it here; PlugBeacon "
                     "releases the local radio first so one process owns it.")
        self._set_controls(self._service_ready and not self._busy)

    def _set_controls(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in self._controls:
            try:
                if widget is self.device_box:
                    widget.configure(state="readonly" if enabled
                                     else "disabled")
                else:
                    widget.configure(state=state)
            except tk.TclError:
                pass

    def _start_service(self) -> None:
        if self._service_busy or self._closed:
            return
        if self.app._busy:
            messagebox.showinfo("Please wait",
                                "A radio command is still running.",
                                parent=self)
            return
        self._service_busy = True
        self._sync_service_ui()
        self.hint_var.set("Starting the background service…")
        was_service = self.app.is_service_mode()
        if not was_service:
            self.app.release_radio()

        def work():
            try:
                info = self.app.service_manager.start(
                    wait=20.0, exit_with_pid=os.getpid())
                error = ""
            except Exception as exc:
                info = None
                error = str(exc) or type(exc).__name__
            self.app.post(lambda: self._service_started(info, error))

        threading.Thread(target=work, name="plugbeacon-mesh-service",
                         daemon=True).start()

    def _service_started(self, info, error: str) -> None:
        if self._closed:
            return
        self._service_busy = False
        if error or info is None:
            self.hint_var.set(f"Could not start the service: {error}")
            if not self.app.is_service_mode():
                self.app.restore_local_transport()
            self._sync_service_ui()
            return
        try:
            self.app.use_service(info)
        except Exception as exc:
            self.hint_var.set(f"Could not attach to the service: {exc}")
            self._sync_service_ui()
            return
        self.app._service_owned = True
        self._service_ready = True
        self.hint_var.set("Service started. Reading mesh bulbs…")
        self._sync_service_ui()
        self._refresh()

    def _info(self) -> dict:
        info = self.app.service_manager.info()
        if info is None:
            raise ServiceError("the background service is not running")
        return info

    # -- background operations -------------------------------------------
    def _run(self, work, done, *, busy: bool, label: str = "") -> None:
        if self._closed:
            return
        if busy:
            if self._busy:
                return
            self._busy = True
            self._set_controls(False)
            if label:
                self.hint_var.set(label)

        def worker():
            try:
                result = work(self._info())
                error = ""
            except Exception as exc:
                result = None
                error = str(exc) or type(exc).__name__
            self.app.post(
                lambda: self._complete(done, result, error, busy))

        threading.Thread(target=worker, name="plugbeacon-mesh-request",
                         daemon=True).start()

    def _complete(self, done, result, error: str, busy: bool) -> None:
        if self._closed:
            return
        if busy:
            self._busy = False
            self._set_controls(self._service_ready)
        if error:
            self.hint_var.set(f"Mesh error: {error}")
            return
        try:
            done(result)
        except tk.TclError:
            pass

    # -- devices and status ----------------------------------------------
    @staticmethod
    def _label(device: dict) -> str:
        return (f"{device.get('name') or 'Bulb'} "
                f"(0x{int(device.get('unicast', 0)):04x})")

    def _selected(self) -> dict | None:
        value = self.device_var.get()
        for device in self._devices:
            if value == self._label(device):
                return device
        return None

    def _refresh(self, select_unicast: int | None = None) -> None:
        if not self._service_ready or self._closed:
            return
        self._pending_select = select_unicast
        self._run(
            lambda info: service_client.mesh_devices(info),
            self._devices_ready, busy=True, label="Reading mesh bulbs…")

    def select(self, unicast: int | None) -> None:
        """Show and refresh one bulb, used when the main list changes."""
        if unicast is None:
            return
        try:
            self.lift()
            self.focus_force()
        except tk.TclError:
            pass
        if self._service_ready:
            self._refresh(select_unicast=int(unicast))

    def _open_retries(self) -> None:
        dialog = self._retries_dialog
        if dialog is not None:
            try:
                if dialog.winfo_exists():
                    dialog.lift()
                    dialog.focus_force()
                    dialog._refresh()
                    return
            except tk.TclError:
                pass
        self._retries_dialog = RetriesDialog(self.app, owner=self)

    def _show_mesh_info(self, mesh: dict) -> None:
        self._mesh_info = dict(mesh or {})
        path = self._mesh_info.get("path") or "—"
        controller = self._mesh_info.get("controller")
        try:
            controller = (int(controller)
                          if controller is not None else None)
        except (TypeError, ValueError):
            controller = None
        if controller is not None:
            self.mesh_label.configure(text=f"Mesh keys: {path}")
            self.controller_button.configure(
                text=f"Controller 0x{controller:04x}…")
        else:
            self.mesh_label.configure(text=f"Mesh keys: {path}")
            self.controller_button.configure(text="Controller…")

    def _devices_ready(self, reply: dict) -> None:
        mesh = reply.get("mesh") or {}
        self._devices = list(reply.get("devices") or [])
        self._show_mesh_info(mesh)
        wanted = self._pending_select
        self._pending_select = None
        previous = self._selected()
        previous_id = previous.get("unicast") if previous else None
        if wanted is None:
            wanted = previous_id
        labels = [self._label(device) for device in self._devices]
        self.device_box.configure(values=labels)
        chosen = None
        if wanted is not None:
            for index, device in enumerate(self._devices):
                if int(device.get("unicast", 0)) == int(wanted):
                    chosen = labels[index]
                    break
        if chosen is None and labels:
            chosen = labels[0]
        if chosen:
            self.device_var.set(chosen)
            self._do_status()
        else:
            self.device_var.set("")
            self.status_label.configure(text="No bulbs in the mesh yet.")
            self.hint_var.set(
                "No bulbs yet.  Use “Add device…” in the main PlugBeacon "
                "window with a factory-reset lamp, or import a mesh backup.")
        if not mesh.get("available", True) and mesh.get("error"):
            self.hint_var.set(f"Mesh unavailable: {mesh['error']}")
        elif mesh.get("legacy_import"):
            self.hint_var.set(mesh["legacy_import"])

    def _do_status(self) -> None:
        device = self._selected()
        if device is None or self._busy or not self._service_ready:
            return
        unicast = int(device.get("unicast", 0))
        self._run(
            lambda info: service_client.mesh_status(info, unicast),
            self._show_status, busy=False)

    def _show_status(self, reply: dict) -> None:
        self._last_status = reply or {}
        status = self._last_status
        name = status.get("name") or "Bulb"
        bits = []
        if status.get("on") is True:
            bits.append("On")
        elif status.get("on") is False:
            bits.append("Off")
        if status.get("level_pct") is not None:
            bits.append(f"{int(status['level_pct'])}%")
        if status.get("temperature"):
            bits.append(f"{int(status['temperature'])} K")
        if status.get("mode") == "colour":
            bits.append(f"hue {status.get('hue')}°, "
                        f"sat {status.get('saturation')}%")
        text = "  ·  ".join(bits) if bits else "No status reported"
        self.status_label.configure(text=f"{name}: {text}")
        if status.get("level_pct") is not None:
            level = max(0, min(100, int(status["level_pct"])))
            self.level_var.set(level)
            self.level_value.configure(text=f"{level}%")
        if status.get("temperature"):
            self.temp_var.set(int(status["temperature"]))
            self.temp_value.configure(
                text=f"{int(status['temperature'])} K")
        span = status.get("temperature_range")
        if isinstance(span, (list, tuple)) and len(span) == 2:
            low, high = int(span[0]), int(span[1])
            if 1000 <= low < high <= 10000:
                self.temp_scale.configure(from_=low, to=high)
        self.hint_var.set("")
        self.app.note_bulb_status(status)

    # -- controls --------------------------------------------------------
    def _control(self, action: str, value) -> None:
        device = self._selected()
        if device is None:
            messagebox.showinfo("No bulb", "Select a bulb first.", parent=self)
            return
        if not self._service_ready:
            messagebox.showinfo(
                "Service required",
                "Start the background service before controlling bulbs.",
                parent=self)
            return
        unicast = int(device.get("unicast", 0))
        label = {
            "power": "Switching the bulb…",
            "level": "Setting brightness…",
            "temperature": "Setting colour temperature…",
            "colour": "Setting colour…",
        }.get(action, "Sending mesh command…")
        self._run(
            lambda info: service_client.mesh_control(
                info, unicast, action, value),
            self._show_status, busy=True, label=label)

    # -- controller identity ---------------------------------------------
    @staticmethod
    def _parse_unicast(text: str) -> int:
        text = (text or "").strip()
        if not text:
            raise ValueError("Enter a unicast address such as 0x7fff.")
        try:
            return (int(text, 16) if text.lower().startswith("0x")
                    else int(text, 10))
        except ValueError as exc:
            raise ValueError(
                "Enter a unicast address such as 0x7fff or 32767.") from exc

    def _change_controller(self) -> None:
        if self._closed or self._busy:
            return
        if not self._service_ready:
            messagebox.showinfo(
                "Service required",
                "Start the background service before changing the "
                "controller address.", parent=self)
            return
        current = self._mesh_info.get("controller")
        try:
            current = int(current) if current is not None else None
        except (TypeError, ValueError):
            current = None
        initial = f"0x{current:04x}" if current is not None else "0x0001"
        text = simpledialog.askstring(
            "Controller address",
            "Mesh unicast address this computer uses:\n\n"
            "Give each computer its own address when they share the same "
            "bulbs (for example 0x7fff on the second one).\n"
            "Only one controller should run at a time.",
            initialvalue=initial, parent=self)
        if text is None:
            return
        try:
            address = self._parse_unicast(text)
        except ValueError as exc:
            messagebox.showerror("Controller address", str(exc), parent=self)
            return
        if not 0x0001 <= address <= 0x7FFF:
            messagebox.showerror(
                "Controller address",
                "Controller address must be between 0x0001 and 0x7fff.",
                parent=self)
            return
        if current is not None and address == current:
            self.hint_var.set(
                f"Controller address is already 0x{address:04x}.")
            return
        if not messagebox.askyesno(
                "Change controller address",
                f"Use 0x{address:04x} as this computer's mesh controller "
                "address?\n\n"
                "No bulb is re-provisioned or reset. The mesh link reconnects "
                "with the new source address, and the message counter jumps "
                "forward for safety.\n\n"
                "Use a different address on each computer that shares these "
                "bulbs, and keep only one controller active at a time.",
                parent=self):
            return
        self._run(
            lambda info: service_client.mesh_set_controller(info, address),
            self._controller_changed, busy=True,
            label=f"Changing the controller address to 0x{address:04x}…")

    def _controller_changed(self, reply: dict) -> None:
        mesh = reply.get("mesh") or {}
        self._show_mesh_info(mesh)
        summary = (reply.get("summary")
                   or "This computer's controller address was updated.")
        self._last_status = {}
        self.device_var.set("")
        controller = mesh.get("controller")
        try:
            controller = (int(controller)
                          if controller is not None else None)
        except (TypeError, ValueError):
            controller = None
        if controller is not None:
            self.status_label.configure(
                text=f"Reconnecting as 0x{controller:04x}…")
        else:
            self.status_label.configure(
                text="Reconnecting with the new address…")
        self.hint_var.set(summary)
        messagebox.showinfo("Controller address", summary, parent=self)
        self._refresh()

    # -- polling and teardown --------------------------------------------
    def _poll(self) -> None:
        self._poll_id = None
        if self._closed:
            return
        try:
            if not self.winfo_exists() or not self.app.winfo_viewable():
                self._close()
                return
        except tk.TclError:
            self._close()
            return
        if not self._service_ready and self.app.is_service_mode():
            self._service_ready = True
            self._sync_service_ui()
            self._refresh()
        elif self._service_ready and not self._busy:
            if not self._devices:
                self._refresh()
            else:
                self._do_status()
        self._poll_id = self.after(self.POLL_MS, self._poll)

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._poll_id is not None:
            try:
                self.after_cancel(self._poll_id)
            except tk.TclError:
                pass
            self._poll_id = None
        if getattr(self.app, "_bulbs_dialog", None) is self:
            self.app._bulbs_dialog = None
        if self._service_ready:
            info = self.app.service_manager.info()
            if info is not None:
                def release():
                    try:
                        service_client.mesh_release(info, timeout=12.0)
                    except Exception:
                        pass

                threading.Thread(target=release,
                                 name="plugbeacon-mesh-release",
                                 daemon=True).start()
        self.destroy()


class RetriesDialog(tk.Toplevel):
    """Show and cancel retries queued by scheduled plug and mesh runs.

    A device that failed a scheduled action is retried once a minute until it
    succeeds.  This window is the monitoring and cleanup view: it refreshes
    itself, and one or all pending retries can be dropped without touching
    the schedules that created them.
    """

    POLL_MS = 3000

    def __init__(self, app: "PlugBeaconApp",
                 owner: "BulbsDialog | SchedulesDialog | None" = None):
        super().__init__(app)
        self.app = app
        self.owner = owner
        self.title("Pending retries")
        self.transient(owner or app)
        self.geometry("900x420")
        self.minsize(720, 340)
        self._closed = False
        self._busy = False
        self._items: list[dict] = []
        self._poll_id = None
        self._owner_had_grab = False
        if owner is not None:
            try:
                self._owner_had_grab = owner.grab_current() is owner
            except (AttributeError, tk.TclError):
                self._owner_had_grab = False
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        if self._owner_had_grab:
            # SchedulesDialog is modal; transfer its grab so this window can
            # be used, then give the grab back when it closes.
            try:
                self.grab_set()
            except tk.TclError:
                self._owner_had_grab = False
        self._refresh()
        self._poll_id = self.after(self.POLL_MS, self._poll)

    # -- layout ----------------------------------------------------------
    def _build(self) -> None:
        root = ttk.Frame(self, padding=12)
        root.grid(row=0, column=0, sticky="nsew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        ttk.Label(root, text="Scheduled retries",
                  font=("TkDefaultFont", 14, "bold")).grid(
            row=0, column=0, sticky="w")
        self.summary_var = tk.StringVar(value="Reading pending retries…")
        ttk.Label(root, textvariable=self.summary_var,
                  foreground="#555555", justify="left",
                  wraplength=740).grid(
            row=1, column=0, sticky="w", pady=(2, 8))

        table = ttk.Frame(root)
        table.grid(row=2, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        columns = ("device", "type", "action", "schedule", "next",
                   "attempts", "error")
        self.tree = ttk.Treeview(
            table, columns=columns, show="headings", selectmode="browse")
        for key, text, width, stretch in (
                ("device", "Device", 210, False),
                ("type", "Type", 60, False),
                ("action", "Action", 90, False),
                ("schedule", "Schedule", 150, False),
                ("next", "Next attempt", 145, False),
                ("attempts", "Tries", 45, False),
                ("error", "Last error", 220, True)):
            self.tree.heading(key, text=text)
            self.tree.column(key, width=width, stretch=stretch,
                             anchor="w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(table, orient="vertical",
                               command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>",
                       lambda _event: self._sync_buttons())
        self.tree.bind("<Double-1>",
                       lambda _event: self._cancel_selected())

        buttons = ttk.Frame(root)
        buttons.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        self.refresh_button = ttk.Button(
            buttons, text="Refresh", command=self._refresh)
        self.refresh_button.pack(side="left")
        self.cancel_button = ttk.Button(
            buttons, text="Cancel selected", command=self._cancel_selected)
        self.cancel_button.pack(side="left", padx=(6, 0))
        self.cancel_all_button = ttk.Button(
            buttons, text="Cancel all", command=self._cancel_all)
        self.cancel_all_button.pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Close", command=self._close).pack(
            side="right")

        ttk.Label(
            root,
            text="Retries stop on their own when the device succeeds.  A new "
                 "schedule trigger for the same device replaces its pending "
                 "retry.  Cancelling here leaves every schedule unchanged.",
            foreground="#555555", justify="left", wraplength=850).grid(
            row=4, column=0, sticky="w", pady=(8, 0))
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        enabled = not self._busy
        selected = bool(self.tree.selection())
        self.refresh_button.configure(
            state="normal" if enabled else "disabled")
        self.cancel_button.configure(
            state="normal" if enabled and selected else "disabled")
        self.cancel_all_button.configure(
            state="normal" if enabled and self._items else "disabled")

    # -- service plumbing ------------------------------------------------
    def _run(self, work, done, label: str) -> None:
        if self._closed or self._busy:
            return
        self._busy = True
        self._sync_buttons()
        self.summary_var.set(label)

        def worker():
            try:
                info = self.app.service_manager.info()
                if info is None:
                    raise ServiceError(
                        "the background service is not running")
                reply = work(info)
                error = ""
            except Exception as exc:
                reply = None
                error = str(exc) or type(exc).__name__
            self.app.post(lambda: self._done(done, reply, error))

        threading.Thread(target=worker, name="plugbeacon-mesh-retries",
                         daemon=True).start()

    def _done(self, done, reply, error: str) -> None:
        if self._closed:
            return
        self._busy = False
        if error:
            self._items = []
            for row in self.tree.get_children():
                self.tree.delete(row)
            self.summary_var.set(
                f"Could not read pending retries: {error}")
            self._sync_buttons()
            return
        done(reply)

    def _refresh(self) -> None:
        self._run(lambda info: service_client.scheduled_retries(info),
                  self._show, "Reading pending retries…")

    @staticmethod
    def _item_iid(item: dict) -> str:
        kind = str(item.get("kind") or "mesh")
        target = str(item.get("target") or item.get("key") or "")
        return f"{kind}:{target}"

    def _show(self, reply: dict) -> None:
        self._items = list(reply.get("retries") or [])
        selection = self.tree.selection()
        wanted = selection[0] if selection else None
        for row in self.tree.get_children():
            self.tree.delete(row)
        for item in self._items:
            due_in = float(item.get("due_in") or 0)
            kind = str(item.get("kind") or "mesh")
            values = (
                str(item.get("name") or item.get("target") or ""),
                "Plug" if kind == "plug" else "Bulb",
                str(item.get("action_text") or item.get("action") or ""),
                str(item.get("source") or ""),
                f"{item.get('next_at') or '—'} (in {due_in:.0f} s)",
                str(item.get("attempts") or 0),
                str(item.get("error") or ""),
            )
            self.tree.insert("", "end", iid=self._item_iid(item),
                             values=values)
        if wanted and self.tree.exists(str(wanted)):
            self.tree.selection_set(str(wanted))
        count = int(reply.get("count") or len(self._items))
        if count:
            noun = "device" if count == 1 else "devices"
            self.summary_var.set(
                f"{count} {noun} waiting for a retry.  Retries run once a "
                "minute and stop as soon as the device succeeds.")
        else:
            self.summary_var.set(
                "No pending retries.  Failed scheduled actions are retried "
                "once a minute until they succeed.")
        self._sync_buttons()

    # -- cancellation ----------------------------------------------------
    def _selected_item(self) -> dict | None:
        selection = self.tree.selection()
        if not selection:
            return None
        wanted = selection[0]
        for item in self._items:
            if self._item_iid(item) == wanted:
                return item
        return None

    def _cancel_selected(self) -> None:
        item = self._selected_item()
        if item is None or self._busy:
            return
        kind = str(item.get("kind") or "mesh")
        target = item.get("target") or str(item.get("key") or "")
        label = f"{item.get('name') or target} ({target})"
        what = "plug" if kind == "plug" else "bulb"
        if not messagebox.askyesno(
                "Cancel retry",
                f"Stop retrying {label}?\n\n"
                f"The pending scheduled action is dropped.  The {what} keeps "
                "its current state, and the schedule itself is unchanged.  "
                "An attempt already in progress may still finish.",
                parent=self):
            return
        self._run(
            lambda info: service_client.retry_cancel(
                info, kind=kind, target=target),
            self._cancelled, f"Cancelling the retry for {label}…")

    def _cancel_all(self) -> None:
        if self._busy or not self._items:
            return
        count = len(self._items)
        noun = "device" if count == 1 else "devices"
        if not messagebox.askyesno(
                "Cancel all retries",
                f"Stop retrying {count} {noun}?\n\n"
                "Pending scheduled actions are dropped.  Schedules are "
                "unchanged, so the next trigger runs normally.  An attempt "
                "already in progress may still finish.",
                parent=self):
            return
        self._run(
            lambda info: service_client.retry_cancel(info),
            self._cancelled, "Cancelling every pending retry…")

    def _cancelled(self, reply: dict) -> None:
        removed = int(reply.get("cancelled") or 0)
        self._show(reply)
        if not removed:
            self.summary_var.set(
                "No pending retry was cancelled; it may have just run or "
                "been replaced by a newer trigger.")
            return
        noun = "retry" if removed == 1 else "retries"
        if self._items:
            self.summary_var.set(
                f"Cancelled {removed} pending {noun}.  "
                f"{len(self._items)} still waiting.")
        else:
            self.summary_var.set(
                f"Cancelled {removed} pending {noun}.  Nothing is waiting "
                "now.")

    # -- polling and teardown --------------------------------------------
    def _poll(self) -> None:
        self._poll_id = None
        if self._closed:
            return
        try:
            if not self.winfo_exists() or not self.app.winfo_viewable():
                self._close()
                return
        except tk.TclError:
            self._close()
            return
        if not self._busy:
            self._refresh()
        self._poll_id = self.after(self.POLL_MS, self._poll)

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._poll_id is not None:
            try:
                self.after_cancel(self._poll_id)
            except tk.TclError:
                pass
            self._poll_id = None
        if (self.owner is not None
                and getattr(self.owner, "_retries_dialog", None) is self):
            self.owner._retries_dialog = None
        if self._owner_had_grab and self.owner is not None:
            try:
                if self.owner.winfo_exists():
                    self.owner.grab_set()
            except tk.TclError:
                pass
        self.destroy()


# Backwards-compatible name for callers that only knew about mesh retries.
MeshRetriesDialog = RetriesDialog


class ProvisionBulbDialog(tk.Toplevel):
    """Find a factory-reset lamp and add it to this computer's mesh."""

    def __init__(self, app: "PlugBeaconApp", owner=None):
        super().__init__(app)
        self.app = app
        self.owner = owner or app
        self.title("Add a mesh bulb")
        self.transient(self.owner)
        self.resizable(False, False)
        self._closed = False
        self._busy = False
        self._provisioning = False
        self._found: list[dict] = []
        self._inputs: list[tk.Widget] = []
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.grab_set()
        self.after(120, self._scan)

    def _build(self) -> None:
        frame = ttk.Frame(self, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)

        ttk.Label(
            frame, justify="left", wraplength=560,
            text=("Put the bulb into its factory-reset / pairing state, then "
                  "scan.  For most lamps that means switching it off and on "
                  "five times, or holding the remote's pair button; the lamp "
                  "usually pulses to confirm.\n\n"
                  "A bulb that already belongs to a mesh (including this "
                  "one) must be reset first, otherwise it does not advertise "
                  "as unprovisioned."),
        ).grid(row=0, column=0, sticky="w")

        self.hint_var = tk.StringVar(value="Scanning for unprovisioned bulbs…")
        ttk.Label(frame, textvariable=self.hint_var, foreground="#555555",
                  justify="left", wraplength=560).grid(
            row=1, column=0, sticky="w", pady=(10, 4))

        self.tree = ttk.Treeview(
            frame, columns=("address", "name", "uuid"), show="headings",
            height=5, selectmode="browse")
        for column, text, width in (("address", "Address", 150),
                                    ("name", "Advertised name", 170),
                                    ("uuid", "Device UUID", 240)):
            self.tree.heading(column, text=text)
            self.tree.column(column, width=width, anchor="w")
        self.tree.grid(row=2, column=0, sticky="ew")
        self.tree.bind("<<TreeviewSelect>>", self._picked)

        ttk.Label(frame, text="Name for this bulb:").grid(
            row=3, column=0, sticky="w", pady=(12, 0))
        self.name_var = tk.StringVar()
        self.name_entry = ttk.Entry(frame, textvariable=self.name_var,
                                    width=40)
        self.name_entry.grid(row=4, column=0, sticky="ew", pady=(4, 0))

        buttons = ttk.Frame(frame)
        buttons.grid(row=5, column=0, sticky="ew", pady=(12, 0))
        self.scan_button = ttk.Button(buttons, text="Scan again",
                                      command=self._scan)
        self.scan_button.pack(side="left")
        self.add_button = ttk.Button(buttons, text="Add to mesh",
                                     command=self._provision)
        self.add_button.pack(side="left", padx=(6, 0))
        ttk.Button(buttons, text="Close", command=self._close).pack(
            side="right")
        self._inputs.extend([self.tree, self.name_entry, self.scan_button,
                             self.add_button])
        self._set_inputs(True)

    def _set_inputs(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in self._inputs:
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass

    def _service_info(self):
        info = self.app.service_manager.info()
        if info is None:
            self.hint_var.set("The background service is not running.")
            return None
        return info

    # -- scanning --------------------------------------------------------
    def _scan(self) -> None:
        if self._busy or self._closed:
            return
        info = self._service_info()
        if info is None:
            return
        self._busy = True
        self._set_inputs(False)
        self.hint_var.set("Scanning for unprovisioned bulbs (about 10 s)…")

        def work():
            try:
                reply = service_client.mesh_scan(info, seconds=10.0)
                error = ""
            except Exception as exc:
                reply = {}
                error = str(exc) or type(exc).__name__
            self.app.post(lambda: self._scanned(reply, error))

        threading.Thread(target=work, name="plugbeacon-bulb-scan",
                         daemon=True).start()

    def _scanned(self, reply: dict, error: str) -> None:
        if self._closed:
            return
        self._busy = False
        self._set_inputs(True)
        if error:
            self.hint_var.set(f"Scan failed: {error}")
            return
        self._found = list(reply.get("unprovisioned") or [])
        for item in self.tree.get_children():
            self.tree.delete(item)
        for index, item in enumerate(self._found):
            self.tree.insert(
                "", "end", iid=str(index),
                values=(item.get("address") or "—",
                        item.get("name") or "—",
                        item.get("uuid") or "—"))
        if self._found:
            self.tree.selection_set("0")
            self._picked()
            self.hint_var.set(
                f"Found {len(self._found)} unprovisioned bulb(s).  Select "
                "the one you just reset, then choose “Add to mesh”.")
        else:
            self.name_var.set("")
            self.hint_var.set(
                "No unprovisioned bulbs found.  Reset the lamp (off/on five "
                "times) so it advertises, then scan again.  A lamp that is "
                "already on another network must be reset first.")

    def _selected(self) -> dict | None:
        selection = self.tree.selection()
        if not selection:
            return None
        try:
            return self._found[int(selection[0])]
        except (IndexError, ValueError):
            return None

    def _picked(self, _event=None) -> None:
        item = self._selected()
        if item is None or self.name_var.get().strip():
            return
        name = (item.get("name") or "").strip()
        suffix = str(item.get("uuid") or "").replace("-", "")[-4:].upper()
        self.name_var.set(name or (f"Bulb {suffix}" if suffix else "Bulb"))

    # -- provisioning ----------------------------------------------------
    def _provision(self) -> None:
        if self._busy or self._closed:
            return
        item = self._selected()
        if item is None:
            messagebox.showinfo(
                "No bulb selected",
                "Scan, then select the bulb you factory-reset.", parent=self)
            return
        name = self.name_var.get().strip() or "Bulb"
        if not messagebox.askyesno(
                "Add bulb to the mesh",
                f"Provision this bulb as {name!r}?\n\n"
                "This takes one to three minutes.  Keep the lamp powered "
                "and close to the computer, and leave PlugBeacon running "
                "until it finishes.\n\n"
                "The bulb receives the mesh keys from this computer; no "
                "cloud account or vendor app is used.", parent=self):
            return
        info = self._service_info()
        if info is None:
            return
        uuid = item.get("uuid") or None
        self._busy = True
        self._provisioning = True
        self._set_inputs(False)
        self.hint_var.set(
            "Provisioning… this can take up to three minutes.  Do not "
            "close PlugBeacon or switch the lamp off.")
        self.owner._busy = True
        try:
            self.owner._set_controls(False)
        except (AttributeError, tk.TclError):
            pass
        self.app.begin_busy(f"Adding mesh bulb {name}…")
        def work():
            try:
                reply = service_client.mesh_provision(info, name, uuid)
                error = ""
            except Exception as exc:
                reply = {}
                error = str(exc) or type(exc).__name__
            self.app.post(lambda: self._provisioned(name, reply, error))

        threading.Thread(target=work, name="plugbeacon-bulb-provision",
                         daemon=True).start()

    def _provisioned(self, name: str, reply: dict, error: str) -> None:
        self.app.end_busy()
        self._provisioning = False
        try:
            self.owner._busy = False
            self.owner._set_controls(self.owner._service_ready)
        except (AttributeError, tk.TclError):
            pass
        if self._closed:
            return
        self._busy = False
        self._set_inputs(True)
        if error:
            self.hint_var.set(f"Provisioning failed: {error}")
            messagebox.showerror(
                "Could not add the bulb",
                f"{error}\n\nNothing was added.  Reset the lamp again and "
                "retry; if it still fails, move it closer to the computer.",
                parent=self)
            return
        unicast = int(reply.get("unicast") or 0)
        label = reply.get("name") or name
        self.app.log(
            f"Added mesh bulb {label} at 0x{unicast:04x} "
            f"({len(reply.get('bound_models') or [])} model(s) bound).")
        messagebox.showinfo(
            "Bulb added",
            f"{label} is now part of this mesh at 0x{unicast:04x}.\n\n"
            "Use the bulb controls here, or create a schedule for it.",
            parent=self)
        self.app.refresh_mesh(select_unicast=unicast)
        self._close()

    def _close(self) -> None:
        if self._closed:
            return
        if self._provisioning:
            messagebox.showinfo(
                "Provisioning in progress",
                "Wait for the bulb to finish (up to three minutes), then "
                "close this window.", parent=self)
            return
        self._closed = True
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()


def short_error(message: str) -> str:
    message = " ".join(str(message).split())
    return message if len(message) <= 90 else message[:87] + "…"


class PlugBeaconApp(tk.Tk):
    def __init__(self, store: DeviceStore | None = None, transport=None):
        super().__init__()
        self.title("PlugBeacon — local plug and mesh bulb control")
        self.geometry("1000x680")
        self.minsize(780, 520)

        self.store = store or DeviceStore()
        self.schedule_store = ScheduleStore()
        self.service_manager = ServiceManager()
        self._service_info = None
        self._service_probe = 0.0
        self._service_owned = False
        self._auto_service_id = None
        self._transport_injected = transport is not None
        if transport is None:
            transport = self._preferred_transport()
        self.transport = transport
        self.scanner = Scanner(self.transport, self.log)
        self._queue: queue.Queue = queue.Queue()
        self._busy = False
        self._closing = False
        self._send_lock = threading.Lock()
        self._last: dict[str, tuple[int, float]] = {}
        self._action_buttons: list[ttk.Button] = []
        self.tray = None
        self._force_quit = False
        self._tray_notified = False
        self._scan_paused = False
        self._service_action = False
        self._bulbs_dialog = None
        self._mesh_devices: list[dict] = []
        self._mesh_info: dict = {}
        self._mesh_state: dict[int, dict] = {}
        self._mesh_loading = False
        self._mesh_probe = 0.0

        self.radio_ok, self.radio_message = self.transport.available()
        self.can_send = getattr(self.transport, "can_send", True)
        self._build()
        self._drain_id = self.after(100, self._drain)
        self._refresh_id = self.after(400, self._refresh)
        self._tray_id = self.after(250, self._start_tray)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Control-q>", lambda _event: self._close())

        self.log(f"Devices file: {self.store.path}")
        self.log(f"Radio: {self.transport.name} — {self.radio_message}")
        if isinstance(self.transport, ServiceTransport):
            self.log(
                f"Service: running at {self.service_manager.endpoint(self._service_info)} "
                "— schedules are active")
        else:
            self.log(
                "Service: not started yet — it follows the tray and stops "
                "when PlugBeacon quits")
        if self.radio_ok:
            self.scanner.start()
        else:
            self.log("Scanning is unavailable; export/import still works.")
            messagebox.showwarning(
                "Bluetooth unavailable",
                self.radio_message + "\n\nYou can still export and import "
                "saved keys from this window.")
        if self.radio_ok and not self.can_send:
            messagebox.showwarning(
                "Sending unavailable",
                self.radio_message + "\n\nUse the Radio… button to select a "
                "raw-HCI USB dongle or connect to a Linux radio bridge.  "
                "Device keys can still be exported and imported here.")

    # -- service plumbing -------------------------------------------------
    def _preferred_transport(self):
        """Use a running background service; otherwise the saved radio."""
        info = self.service_manager.info()
        if info is not None and self.service_manager.ping(info, timeout=1.0)[0]:
            self._service_info = info
            return ServiceTransport(self.service_manager, info=info)
        return get_transport()

    def is_service_mode(self) -> bool:
        return isinstance(self.transport, ServiceTransport)

    def release_radio(self) -> None:
        """Stop scanning and close the radio so a service can own it."""
        self.scanner.stop()
        self.scanner.join(2.0)
        try:
            if hasattr(self.transport, "close"):
                self.transport.close()
        except Exception:
            pass
        self.radio_ok = False
        self.radio_message = "radio released while the service starts"
        try:
            self._set_radio(False, self.radio_message)
        except tk.TclError:
            pass

    def use_service(self, info: dict | None = None) -> None:
        info = info or self.service_manager.info()
        if info is None:
            raise ServiceError("the service is not running")
        self._service_info = info
        transport = ServiceTransport(self.service_manager, info=info)
        self.change_transport(transport)
        self.log(
            f"Using the background service at "
            f"{self.service_manager.endpoint(info)}; schedules are active.")
        self._mesh_probe = 0.0
        self.after(50, self._load_mesh_devices)

    def restore_local_transport(self) -> None:
        self._service_owned = False
        self._service_info = None
        try:
            self.store.load()
        except Exception:
            pass
        try:
            self.change_transport(get_transport())
        except Exception as exc:
            self.log(f"Could not reopen the local radio: {exc}")

    # -- service lifecycle ------------------------------------------------
    def _stop_owned_service(self) -> None:
        """Stop a service this app started, so it does not outlive the tray."""
        if not self._service_owned:
            return
        self._service_owned = False
        try:
            if self.service_manager.is_running(timeout=0.5):
                self.log("Stopping the background service…")
                self.service_manager.stop(timeout=4.0)
        except Exception as exc:
            self.log(f"Could not stop the background service: {exc}")

    def _auto_start_service(self) -> None:
        self._auto_service_id = None
        if (self._closing or self.is_service_mode()
                or self._transport_injected):
            return
        if self.service_manager.is_running(timeout=0.5):
            info = self.service_manager.info()
            if info is not None:
                try:
                    self.use_service(info)
                except Exception as exc:
                    self.log(f"Could not attach to the service: {exc}")
            return
        if not service_autostart_enabled():
            self.log("Service auto-start is disabled or supervised externally; "
                     "not starting a private service.")
            self._watch_external_service(8)
            return
        if self._service_action or self._busy:
            self._auto_service_id = self.after(600, self._auto_start_service)
            return

        self._service_action = True
        self.release_radio()
        self.log("Starting the background service…")

        def work():
            try:
                info = self.service_manager.start(
                    wait=20.0, exit_with_pid=os.getpid())
                error = ""
            except Exception as exc:
                info = None
                error = str(exc) or type(exc).__name__
            self.post(lambda: self._auto_service_done(info, error))

        threading.Thread(target=work, name="plugbeacon-auto-service",
                         daemon=True).start()

    def _auto_service_done(self, info, error: str) -> None:
        self._service_action = False
        if self._closing:
            return
        if error or info is None:
            self.log(
                "Could not start the background service automatically: "
                + (error or "unknown error"))
            self.restore_local_transport()
            return
        self._service_owned = True
        try:
            self.use_service(info)
        except Exception as exc:
            self._service_owned = False
            self.log(f"Could not attach to the service: {exc}")
            self.restore_local_transport()
            return
        self.log("Background service started; it stops when PlugBeacon quits.")

    def _watch_external_service(self, attempts: int) -> None:
        """Adopt a service that systemd or plugbeacon-ctl started."""
        self._auto_service_id = None
        if self._closing or self.is_service_mode():
            return
        if self.service_manager.is_running(timeout=0.5):
            info = self.service_manager.info()
            if info is not None:
                try:
                    self.use_service(info)
                    self.log("Using the externally supervised service.")
                except Exception as exc:
                    self.log(f"Could not attach to the service: {exc}")
            return
        if attempts > 0:
            self._auto_service_id = self.after(
                1500, lambda: self._watch_external_service(attempts - 1))
        else:
            self.log(
                "No externally supervised service answered; start it with "
                "systemctl --user start plugbeacon.service or use Service….")

    def open_service_dialog(self) -> None:
        ServiceDialog(self)

    def open_schedules_dialog(self, mesh_unicast=None) -> None:
        SchedulesDialog(self, mesh_unicast=mesh_unicast)

    def open_schedules_for_selection(self) -> None:
        bulbs = [int(value) for kind, value in self._selected_rows()
                 if kind == "bulb"]
        self.open_schedules_dialog(
            mesh_unicast=bulbs[0] if len(bulbs) == 1 else None)

    def open_bulbs_dialog(self, unicast: int | None = None) -> None:
        dialog = self._bulbs_dialog
        if dialog is not None:
            try:
                if dialog.winfo_exists():
                    if unicast is not None:
                        dialog.select(unicast)
                    else:
                        dialog.lift()
                        dialog.focus_force()
                    return
            except tk.TclError:
                pass
        self._bulbs_dialog = BulbsDialog(self, unicast=unicast)

    def open_selected_bulbs(self) -> None:
        rows = self._selected_rows()
        unicast = None
        for kind, value in rows:
            if kind == "bulb":
                unicast = int(value)
                break
        if unicast is None and any(kind == "plug" for kind, _ in rows):
            messagebox.showinfo(
                "Mesh bulb required",
                "Select a mesh bulb to open its brightness and colour "
                "controls.")
            return
        if unicast is None and not self._mesh_devices:
            messagebox.showinfo(
                "No mesh bulbs",
                "No mesh bulbs are in this mesh yet.  Use “Add device…” "
                "with a factory-reset lamp.")
            return
        self.open_bulbs_dialog(unicast=unicast)

    # -- mesh inventory --------------------------------------------------
    def refresh_mesh(self, select_unicast: int | None = None) -> None:
        """Reload the bulb list after add/import/rename/forget."""
        self._load_mesh_devices(force=True)
        dialog = self._bulbs_dialog
        if dialog is not None:
            try:
                if dialog.winfo_exists():
                    dialog._refresh(select_unicast=select_unicast)
            except tk.TclError:
                pass

    def note_bulb_status(self, status: dict) -> None:
        """Remember a status reply so the main table can show bulb state."""
        try:
            unicast = int(status.get("unicast") or 0)
        except (TypeError, ValueError):
            unicast = 0
        if unicast:
            self._mesh_state[unicast] = dict(status)
            self._refresh_table()

    def _maybe_load_mesh(self) -> None:
        if not self.is_service_mode() or self._mesh_loading:
            return
        if not self.radio_ok:
            return
        if time.time() - self._mesh_probe < 4.0:
            return
        self._load_mesh_devices()

    def _load_mesh_devices(self, force: bool = False) -> None:
        if self._closing or self._mesh_loading:
            return
        if not (self.is_service_mode() and self.radio_ok):
            return
        if not force and time.time() - self._mesh_probe < 4.0:
            return
        info = self._service_info or self.service_manager.info()
        if info is None:
            return
        self._mesh_loading = True
        self._mesh_probe = time.time()

        def work():
            try:
                reply = service_client.mesh_devices(info)
                error = ""
            except Exception as exc:
                reply = {}
                error = str(exc) or type(exc).__name__
            self.post(lambda: self._mesh_ready(reply, error))

        threading.Thread(target=work, name="plugbeacon-mesh-list",
                         daemon=True).start()

    def _mesh_ready(self, reply: dict, error: str) -> None:
        self._mesh_loading = False
        if self._closing:
            return
        if error:
            return
        self._mesh_devices = list(reply.get("devices") or [])
        self._mesh_info = dict(reply.get("mesh") or {})
        self._refresh_table()

    @staticmethod
    def _plug_iid(mac: str) -> str:
        return f"plug:{mac}"

    @staticmethod
    def _bulb_iid(unicast) -> str:
        return f"bulb:{int(unicast):04x}"

    def _row_kind_value(self, iid: str):
        if iid.startswith("plug:"):
            return "plug", iid[5:]
        if iid.startswith("bulb:"):
            try:
                return "bulb", int(iid[5:], 16)
            except ValueError:
                return None
        return None

    def _selected_rows(self) -> list[tuple[str, object]]:
        rows = []
        for iid in self.tree.selection():
            item = self._row_kind_value(iid)
            if item is not None:
                rows.append(item)
        return rows

    def _bulb_name(self, unicast) -> str:
        for device in self._mesh_devices:
            if int(device.get("unicast") or 0) == int(unicast):
                return device.get("name") or f"0x{int(unicast):04x}"
        return f"0x{int(unicast):04x}"

    # -- system tray ------------------------------------------------------
    def _start_tray(self) -> None:
        self._tray_id = None
        if self._closing:
            return
        setting = (paths.env("TRAY") or "").strip().lower()
        if setting in ("0", "no", "false", "off"):
            self.log("Tray icon disabled (PLUGBEACON_TRAY).")
            return
        ok, detail = tray_module.available()
        if not ok:
            self.log("Tray icon unavailable: " + detail.replace("\n", " "))
            return
        try:
            self.tray = tray_module.TrayIcon(
                self.service_manager,
                on_show=lambda: self.post(self.show_window),
                on_start=lambda: self.post(
                    lambda: self.service_from_tray("start")),
                on_stop=lambda: self.post(
                    lambda: self.service_from_tray("stop")),
                on_restart=lambda: self.post(
                    lambda: self.service_from_tray("restart")),
                on_quit=lambda: self.post(self._close),
                log=self.log,
            )
            self.tray.start()
        except tray_module.TrayAlreadyRunning as exc:
            self.tray = None
            self.log(f"Tray icon not shown: {exc}.")
        except Exception as exc:
            self.tray = None
            self.log(f"Tray icon unavailable: {exc}")
        else:
            self.log(
                f"Tray icon ready ({self.tray.backend_name}); use it to "
                "reopen the window and control the service.")
            # The service follows the tray: start it here and stop it in
            # _close().  An externally supervised service is adopted instead.
            self._auto_service_id = self.after(300, self._auto_start_service)

    def _pause_scan(self) -> None:
        """Stop discovery while the window is hidden in the tray."""
        if self._scan_paused or self._closing:
            return
        self._scan_paused = True
        if not self.radio_ok:
            return
        self.scanner.stop()
        self.scanner.join(2.0)
        self.scanner.clear()
        self.log("Scanning paused while the window is hidden in the tray.")

    def _resume_scan(self) -> None:
        if not self._scan_paused or self._closing:
            return
        self._scan_paused = False
        if not self.radio_ok:
            return
        self.scanner.start()
        self.log("Scanning resumed.")

    def show_window(self) -> None:
        if self._closing:
            return
        self.deiconify()
        self.lift()
        self._resume_scan()
        try:
            self.attributes("-topmost", True)
            self.after(150, lambda: self.attributes("-topmost", False))
        except tk.TclError:
            pass
        self.focus_force()

    def _on_close(self) -> None:
        if self._closing:
            return
        if (self.tray is not None and self.tray.is_alive()
                and not self._force_quit):
            # Hide the window completely but keep the tray icon (and the
            # service) alive.  A primary click on the icon brings it back.
            error_dialog = getattr(self, "_command_error", None)
            if error_dialog is not None:
                error_dialog._close()
            bulbs = getattr(self, "_bulbs_dialog", None)
            if bulbs is not None:
                try:
                    bulbs._close()
                except tk.TclError:
                    pass
            self.withdraw()
            self._pause_scan()
            if not self._tray_notified:
                self._tray_notified = True
                self.log(
                    "Window closed; PlugBeacon is still running in the tray.")
                self.tray.notify(
                    "PlugBeacon is still running with Bluetooth scanning "
                    "paused.  Use the tray icon to reopen it, or choose "
                    "Quit PlugBeacon to exit.",
                    "PlugBeacon")
            return
        self._close()

    def service_from_tray(self, action: str) -> None:
        """Run a start/stop/restart requested from the tray icon."""
        if self._closing:
            return
        if self._busy:
            message = ("A radio command is still running; try again when it "
                       "finishes.")
            self.log(message)
            if self.tray is not None:
                self.tray.notify(message, "PlugBeacon")
            return
        if self._service_action:
            message = "A service action is already running."
            self.log(message)
            if self.tray is not None:
                self.tray.notify(message, "PlugBeacon")
            return

        self._service_action = True
        was_service = self.is_service_mode()
        owned = self._service_owned
        watch = os.getpid() if (not was_service or owned) else None
        released = False
        if action in ("start", "restart") and not was_service:
            # The service must own the radio; release the local backend first.
            self.release_radio()
            released = True
        label = {"start": "Starting service…", "stop": "Stopping service…",
                 "restart": "Restarting service…"}.get(action, action)
        self.begin_busy(label)
        if self.tray is not None:
            self.tray.set_busy(label)

        def work():
            try:
                if action == "stop":
                    self.service_manager.stop()
                    info = None
                elif action == "restart":
                    info = self.service_manager.restart(
                        wait=15.0, exit_with_pid=watch)
                else:
                    info = self.service_manager.start(
                        wait=15.0, exit_with_pid=watch)
            except Exception as exc:
                # The callback is deferred, so the exception object will be
                # gone by then; pass the message instead.
                error = str(exc)
                self.post(lambda: self._service_from_tray_done(
                    action, None, error, was_service, released))
            else:
                self.post(lambda: self._service_from_tray_done(
                    action, info, None, was_service, released))

        threading.Thread(target=work, name="plugbeacon-tray-service",
                         daemon=True).start()

    def _service_from_tray_done(self, action: str, info, error,
                                was_service: bool, released: bool) -> None:
        self._service_action = False
        if self._closing:
            return
        self.end_busy()
        if self.tray is not None:
            self.tray.set_busy(None)
        if error:
            if released or was_service:
                self.restore_local_transport()
            self.log(f"Service {action} failed: {error}")
            if self.tray is not None:
                self.tray.notify(error, "PlugBeacon service")
            return
        try:
            if action in ("start", "restart") and info is not None:
                if not was_service:
                    self._service_owned = True
                self.use_service(info)
                past = {"start": "started", "restart": "restarted"}[action]
                self.log(
                    f"Service {past} from the tray; schedules are active.")
            elif action == "stop" and was_service:
                self._service_owned = False
                self.restore_local_transport()
                self.log("Service stopped from the tray.")
        except Exception as exc:
            self.log(f"Could not switch radio after the service action: {exc}")

    # -- layout -----------------------------------------------------------
    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=3)
        self.rowconfigure(3, weight=1)

        header = ttk.Frame(self, padding=(12, 10, 12, 2))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="PlugBeacon",
                  font=("TkDefaultFont", 16, "bold")).grid(
            row=0, column=0, sticky="w")
        self.radio_label = ttk.Label(header, text="Starting…")
        self.radio_label.grid(row=0, column=1, sticky="e")
        ttk.Button(header, text="Bulb controls…",
                   command=self.open_selected_bulbs).grid(
            row=0, column=2, sticky="e", padx=(8, 0))
        ttk.Button(header, text="Schedules…",
                   command=self.open_schedules_for_selection).grid(
            row=0, column=3, sticky="e", padx=(8, 0))
        ttk.Button(header, text="Service…",
                   command=self.open_service_dialog).grid(
            row=0, column=4, sticky="e", padx=(8, 0))
        ttk.Button(header, text="Radio…", command=self.open_radio_dialog).grid(
            row=0, column=5, sticky="e", padx=(8, 0))
        ttk.Button(header, text="Quit", command=self._close).grid(
            row=0, column=6, sticky="e", padx=(8, 0))

        controls = ttk.Frame(self, padding=(12, 4, 12, 6))
        controls.grid(row=1, column=0, sticky="ew")

        def button(parent, text, command):
            item = ttk.Button(parent, text=text, command=command)
            self._action_buttons.append(item)
            return item

        row1 = ttk.Frame(controls)
        row1.pack(fill="x")
        button(row1, "On selected", lambda: self.command_selected(1)).pack(
            side="left")
        button(row1, "Off selected", lambda: self.command_selected(0)).pack(
            side="left", padx=(6, 0))
        ttk.Separator(row1, orient="vertical").pack(
            side="left", fill="y", padx=10)
        button(row1, "All on", lambda: self.command_all(1)).pack(side="left")
        button(row1, "All off", lambda: self.command_all(0)).pack(
            side="left", padx=(6, 0))
        ttk.Separator(row1, orient="vertical").pack(
            side="left", fill="y", padx=10)
        self.add_button = button(row1, "Add device…", self.add_device)
        self.add_button.pack(side="left")

        row2 = ttk.Frame(controls)
        row2.pack(fill="x", pady=(6, 0))
        button(row2, "Rename", self.rename_selected).pack(side="left")
        button(row2, "Forget", self.forget_selected).pack(
            side="left", padx=(6, 0))
        ttk.Separator(row2, orient="vertical").pack(
            side="left", fill="y", padx=10)
        self.export_button = ttk.Button(
            row2, text="Export…", command=self.export_devices)
        self.export_button.pack(side="left")
        ttk.Button(row2, text="Import…", command=self.import_devices).pack(
            side="left", padx=(6, 0))

        settings = ttk.Frame(row1)
        settings.pack(side="right")
        ttk.Label(settings, text="Frames:").pack(side="left")
        self.repeats_var = tk.StringVar(value="6")
        ttk.Spinbox(settings, from_=1, to=12, width=4,
                    textvariable=self.repeats_var).pack(
            side="left", padx=(4, 12))
        ttk.Label(settings, text="Hold:").pack(side="left")
        self.hold_var = tk.StringVar(value="0.4")
        ttk.Spinbox(settings, from_=0.1, to=2.0, increment=0.1, width=5,
                    textvariable=self.hold_var).pack(
            side="left", padx=(4, 0))
        ttk.Label(settings, text="s").pack(side="left", padx=(2, 0))

        tree_frame = ttk.Frame(self, padding=(12, 0, 12, 4))
        tree_frame.grid(row=2, column=0, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        columns = ("name", "type", "address", "state", "rssi", "seen",
                   "key", "last")
        self.tree = ttk.Treeview(
            tree_frame, columns=columns, show="headings",
            selectmode="extended")
        headings = {
            "name": ("Name", 200, "w"),
            "type": ("Type", 60, "center"),
            "address": ("Address", 150, "w"),
            "state": ("State", 105, "w"),
            "rssi": ("RSSI", 70, "e"),
            "seen": ("Last seen", 75, "e"),
            "key": ("Key", 90, "w"),
            "last": ("Last command", 110, "w"),
        }
        for column, (text, width, anchor) in headings.items():
            self.tree.heading(column, text=text)
            self.tree.column(column, width=width, anchor=anchor,
                             stretch=column == "name")
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(
            tree_frame, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.tag_configure("pairing", background="#fff4d6")
        self.tree.tag_configure("stale", foreground="#888888")
        self.tree.bind("<<TreeviewSelect>>",
                       lambda _event: self._selection_changed())
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<Delete>", lambda _event: self.forget_selected())

        log_frame = ttk.LabelFrame(self, text="Activity", padding=6)
        log_frame.grid(row=3, column=0, sticky="nsew", padx=12, pady=(0, 4))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, height=7, wrap="word",
                                state="disabled", relief="flat",
                                background="#f7f7f7")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll = ttk.Scrollbar(
            log_frame, orient="vertical", command=self.log_text.yview)
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scroll.set)

        status = ttk.Frame(self, padding=(12, 0, 12, 8))
        status.grid(row=4, column=0, sticky="ew")
        status.columnconfigure(0, weight=1)
        self.status_label = ttk.Label(status, text="", foreground="#555555")
        self.status_label.grid(row=0, column=0, sticky="w")

        self._set_radio(self.radio_ok, self.radio_message)

    def _set_radio(self, ok: bool, message: str) -> None:
        label = "ready" if ok else "unavailable"
        if ok and not self.can_send:
            label = "scan only"
        self.radio_label.configure(
            text=f"{self.transport.name} — {label}",
            foreground="#1a7f37" if ok else "#b00020")

    # -- thread-safe UI plumbing -----------------------------------------
    def post(self, callable_) -> None:
        self._queue.put(("call", callable_))

    def log(self, message: str) -> None:
        line = f"{time.strftime('%H:%M:%S')}  {message}"
        self._queue.put(("log", line))

    def _drain(self) -> None:
        if self._closing:
            return
        while True:
            try:
                kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(payload)
            else:
                try:
                    payload()
                except tk.TclError:
                    pass
        if self._closing:
            return
        self._drain_id = self.after(100, self._drain)

    def _append_log(self, line: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        print(line, flush=True)

    def _close(self) -> None:
        if self._closing:
            return
        self._force_quit = True
        self._closing = True
        for attribute in ("_drain_id", "_refresh_id", "_tray_id",
                          "_auto_service_id"):
            identifier = getattr(self, attribute, None)
            if identifier is not None:
                try:
                    self.after_cancel(identifier)
                except tk.TclError:
                    pass
                setattr(self, attribute, None)
        tray, self.tray = self.tray, None
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        error_dialog = getattr(self, "_command_error", None)
        if error_dialog is not None:
            try:
                error_dialog._close()
            except Exception:
                pass
            self._command_error = None
        bulbs = getattr(self, "_bulbs_dialog", None)
        if bulbs is not None:
            try:
                bulbs._close()
            except tk.TclError:
                pass
        self.scanner.stop()
        self.scanner.join(1.5)
        self._stop_owned_service()
        try:
            if hasattr(self.transport, "close"):
                self.transport.close()
        except Exception:
            pass
        self.destroy()

    def change_transport(self, transport) -> None:
        """Swap the radio backend (BlueZ, raw-HCI dongle, or bridge)."""
        previous = self.transport
        self.scanner.stop()
        self.scanner.join(2.0)
        if previous is not transport and hasattr(previous, "close"):
            try:
                previous.close()
            except Exception:
                pass
        self.transport = transport
        self.scanner = Scanner(transport, self.log)
        self.radio_ok, self.radio_message = transport.available()
        self.can_send = getattr(transport, "can_send", True)
        self._set_radio(self.radio_ok, self.radio_message)
        self.log(f"Radio: {transport.name} — {self.radio_message}")
        if self.radio_ok and not self._scan_paused:
            self.scanner.start()
        self._refresh_status()

    def open_radio_dialog(self) -> None:
        RadioDialog(self)

    # -- settings ---------------------------------------------------------
    def settings(self):
        try:
            repeats = int(self.repeats_var.get())
            hold = float(self.hold_var.get())
        except ValueError:
            messagebox.showerror("Invalid settings",
                                 "Frames and hold must be numbers.")
            return None, None
        if not 1 <= repeats <= 12 or not 0.05 <= hold <= 5.0:
            messagebox.showerror(
                "Invalid settings",
                "Use 1–12 frames and a hold time between 0.05 and 5 seconds.")
            return None, None
        return repeats, hold

    def begin_busy(self, message: str) -> None:
        self._busy = True
        for item in self._action_buttons:
            item.configure(state="disabled")
        self.status_label.configure(text=message, foreground="#b35900")

    def end_busy(self) -> None:
        self._busy = False
        for item in self._action_buttons:
            item.configure(state="normal")
        self.status_label.configure(text="", foreground="#555555")
        self._refresh_status()

    # -- periodic refresh -------------------------------------------------
    def _refresh(self) -> None:
        if self._closing:
            return
        self._maybe_load_mesh()
        self._refresh_table()
        self._refresh_status()
        if not self._closing:
            self._refresh_id = self.after(500, self._refresh)

    def _refresh_table(self) -> None:
        if self._closing:
            return
        now = time.time()
        adverts = {advert.mac: advert for advert in self.scanner.snapshot()}
        desired: list[tuple[str, tuple, tuple]] = []

        for device in sorted(self.store.devices.values(),
                             key=lambda d: d.name.lower()):
            advert = adverts.get(device.mac)
            age = now - advert.seen if advert else float("inf")
            state = _status_text(advert, age)
            rssi = (f"{advert.rssi} dBm"
                    if advert and age <= STALE_AFTER else "")
            seen = "—" if advert is None else _ago(age)
            key_label = ("factory" if device.key == PAIR_KEY
                         else device.key[:4].hex() + "…")
            last = self._last.get(self._plug_iid(device.mac))
            last_label = (f"{'ON' if last[0] else 'OFF'} "
                          f"{_ago(now - last[1])}" if last else "")
            tags = ()
            if advert and advert.pairing and age <= STALE_AFTER:
                tags = ("pairing",)
            elif advert is None or age > STALE_AFTER:
                tags = ("stale",)
            values = (device.name, "Plug", device.display_mac, state, rssi,
                      seen, key_label, last_label)
            desired.append((self._plug_iid(device.mac), values, tags))

        mesh_available = self.is_service_mode() and self.radio_ok
        for device in sorted(self._mesh_devices,
                             key=lambda d: (d.get("name") or "").lower()):
            unicast = int(device.get("unicast") or 0)
            if not unicast:
                continue
            status = self._mesh_state.get(unicast) or {}
            if status.get("on") is True:
                state = "On"
            elif status.get("on") is False:
                state = "Off"
            elif status.get("level_pct") is not None:
                state = f"{int(status['level_pct'])}%"
            else:
                state = "—"
            if status.get("on") is True and status.get("level_pct") is not None:
                state += f" {int(status['level_pct'])}%"
            last = self._last.get(self._bulb_iid(unicast))
            last_label = (f"{'ON' if last[0] else 'OFF'} "
                          f"{_ago(now - last[1])}" if last else "")
            tags = () if mesh_available else ("stale",)
            values = (device.get("name") or f"0x{unicast:04x}", "Bulb",
                      f"0x{unicast:04x}", state, "", "", "mesh", last_label)
            desired.append((self._bulb_iid(unicast), values, tags))

        for position, (iid, values, tags) in enumerate(desired):
            if self.tree.exists(iid):
                self.tree.item(iid, values=values, tags=tags)
                self.tree.move(iid, "", position)
            else:
                self.tree.insert("", position, iid=iid, values=values,
                                 tags=tags)
        wanted = {iid for iid, _values, _tags in desired}
        for item in set(self.tree.get_children()) - wanted:
            self.tree.delete(item)

    def _selection_changed(self) -> None:
        # Adding a device is always a choice between plug and mesh bulb;
        # making the label follow the table selection hid one of them.
        try:
            self.add_button.configure(text="Add device…")
        except (AttributeError, tk.TclError):
            pass

    def _check_service_state(self) -> None:
        if not isinstance(self.transport, ServiceTransport):
            return
        # Ping periodically (not on every 500 ms refresh) so a crashed daemon
        # shows up as stopped even when service.json is still on disk.
        now = time.time()
        if now - self._service_probe >= 5.0:
            self._service_probe = now
            running = self.service_manager.is_running(timeout=0.5)
        else:
            running = self.service_manager.info() is not None
        info = self.service_manager.info() if running else None
        if info is None:
            if self.radio_ok:
                self.radio_ok = False
                self.radio_message = "the background service is not running"
                self._set_radio(False, self.radio_message)
                self.log(
                    "Service stopped.  Start it from Service… or choose a "
                    "local radio in Radio….")
            return
        self._service_info = info
        if getattr(self.transport, "_info", None) != info:
            self.transport._info = info
        if not self.radio_ok:
            self.radio_ok = True
            self.radio_message = (
                f"background service at {self.service_manager.endpoint(info)}")
            self._set_radio(True, self.radio_message)

    def _refresh_status(self) -> None:
        if self._busy:
            return
        self._check_service_state()
        adverts = self.scanner.snapshot(max_age=STALE_AFTER)
        visible = sum(1 for device in self.store.devices.values()
                      if any(a.mac == device.mac for a in adverts))
        pairing = sum(1 for advert in adverts if advert.pairing)
        unknown = sum(1 for advert in adverts
                      if self.store.get(advert.mac) is None)
        parts = [
            f"{len(self.store.devices)} plug"
            + ("" if len(self.store.devices) == 1 else "s"),
            f"{visible} visible",
        ]
        if self._mesh_devices:
            parts.insert(1, f"{len(self._mesh_devices)} bulb"
                         + ("" if len(self._mesh_devices) == 1 else "s"))
            if not (self.is_service_mode() and self.radio_ok):
                parts.append("bulbs offline")
        if pairing:
            parts.append(f"{pairing} in pairing mode")
        if unknown:
            parts.append(f"{unknown} unsaved nearby")
        self.status_label.configure(text=" · ".join(parts))
        if self.radio_ok:
            label = "scanning" if self.can_send else "scanning (scan only)"
            self.radio_label.configure(
                text=f"{self.transport.name} — {label}",
                foreground="#1a7f37")

    # -- commands ---------------------------------------------------------
    def command_selected(self, value: int) -> None:
        rows = self._selected_rows()
        if not rows:
            messagebox.showinfo(
                "No selection",
                "Select one or more plugs or bulbs in the list first.\n"
                "Use Ctrl+click or Shift+click to select several.")
            return
        self._start_command(rows, value)

    def command_all(self, value: int) -> None:
        rows = [("plug", mac) for mac in self.store.devices]
        rows.extend(("bulb", int(device.get("unicast") or 0))
                    for device in self._mesh_devices
                    if int(device.get("unicast") or 0))
        if not rows:
            messagebox.showinfo("No devices",
                                "Add a plug or a mesh bulb first.")
            return
        self._start_command(rows, value, skip_unavailable_bulbs=True)

    def _start_command(self, rows, value: int,
                       skip_unavailable_bulbs: bool = False) -> None:
        """Send to ``(kind, value)`` rows.

        Each row is ``("plug", mac)`` or ``("bulb", unicast)``.
        """
        if self._busy:
            self.log("Ignored: another radio action is still running.")
            return
        plugs = [value for kind, value in rows if kind == "plug"]
        bulbs = [int(value) for kind, value in rows if kind == "bulb"]
        if plugs:
            if not self.radio_ok:
                messagebox.showerror("Bluetooth unavailable",
                                     self.radio_message)
                return
            if not self.can_send:
                messagebox.showerror("Sending unavailable",
                                     self.radio_message)
                return
        if bulbs and not (self.is_service_mode() and self.radio_ok):
            if skip_unavailable_bulbs:
                self.log(
                    f"Skipping {len(bulbs)} mesh bulb(s): start the "
                    "background service to control them.")
                bulbs = []
            else:
                messagebox.showerror(
                    "Service required",
                    "Start the background service before switching mesh "
                    "bulbs.")
                return
        if not plugs and not bulbs:
            messagebox.showinfo("No devices",
                                "Nothing is available to switch.")
            return
        if plugs:
            repeats, hold = self.settings()
            if repeats is None:
                return
        else:
            repeats, hold = 0, 0.0
        total = len(plugs) + len(bulbs)
        self.begin_busy(
            f"Sending {'ON' if value else 'OFF'} to {total} device(s)…")
        threading.Thread(
            target=self._command_worker,
            args=(list(plugs), bulbs, value, repeats, hold),
            daemon=True).start()

    def _command_worker(self, plugs, bulbs, value, repeats, hold) -> None:
        started = time.time()
        plans = []
        bulb_result = None
        plug_error = ""
        bulb_error = ""
        if plugs:
            try:
                self.log(
                    f"Sending {'ON' if value else 'OFF'} to "
                    f"{len(plugs)} plug(s), {repeats} frame(s) each…")
                if isinstance(self.transport, ServiceTransport):
                    # The daemon owns the radio and reserves sequences in one
                    # process, so use its high-level switch operation.
                    result = self.transport.switch(
                        plugs, value, repeats, hold)
                    self.store.load()
                    devices = [self.store.get(mac)
                               for mac in result.get("macs", [])]
                    plans = [(device, []) for device in devices
                             if device is not None]
                else:
                    # Pick up any sequence/key changes made by the service
                    # before building frames locally.
                    self.store.load()
                    plans = send_switch(
                        self.transport, self.store, plugs, value,
                        repeats=repeats, hold=hold,
                        send_lock=self._send_lock)
            except Exception as exc:
                plug_error = str(exc) or type(exc).__name__
                self.log(f"error: {plug_error}")
        if bulbs:
            try:
                info = self._service_info or self.service_manager.info()
                if info is None:
                    raise ServiceError(
                        "the background service is not running")
                bulb_result = service_client.mesh_apply(
                    info, [f"0x{unicast:04x}" for unicast in bulbs],
                    "on" if value else "off")
            except Exception as exc:
                bulb_error = str(exc) or type(exc).__name__
                self.log(f"error: {bulb_error}")
        self.post(lambda: self._finish_command(
            plans, bulbs, bulb_result, value, started,
            plug_error, bulb_error))

    def _finish_command(self, plans, bulbs, bulb_result, value, started,
                        plug_error: str = "", bulb_error: str = "") -> None:
        now = time.time()
        for device, _frames in plans:
            self._last[self._plug_iid(device.mac)] = (value, now)
        ok_bulbs = []
        failures = []
        if bulb_result:
            for item in bulb_result.get("results") or []:
                try:
                    unicast = int(item.get("unicast") or 0)
                except (TypeError, ValueError):
                    continue
                if item.get("ok"):
                    ok_bulbs.append(unicast)
                    self._last[self._bulb_iid(unicast)] = (value, now)
                    status = dict(self._mesh_state.get(unicast) or {})
                    status["on"] = bool(value)
                    self._mesh_state[unicast] = status
                else:
                    failures.append(
                        f"{item.get('name') or f'0x{unicast:04x}'}: "
                        f"{item.get('error') or 'no answer'}")
        if plug_error:
            failures.append(f"plugs: {plug_error}")
        if bulb_error:
            failures.append(f"bulbs: {bulb_error}")
        elapsed = now - started
        parts = []
        if plans:
            parts.append(f"{len(plans)} plug"
                         + ("" if len(plans) == 1 else "s"))
        if ok_bulbs:
            parts.append(f"{len(ok_bulbs)} bulb"
                         + ("" if len(ok_bulbs) == 1 else "s"))
        if parts:
            self.log(
                f"Sent {'ON' if value else 'OFF'} to "
                f"{' and '.join(parts)} in {elapsed:.1f}s.")
        self._refresh_table()
        self.end_busy()
        if failures and not self._closing:
            if plug_error and not bulbs:
                self._command_failed(plug_error)
            else:
                messagebox.showwarning(
                    "Some devices did not answer",
                    "\n".join(failures))

    def _command_failed(self, message: str) -> None:
        self.end_busy()
        if self._closing:
            return
        title = radio.error_title(message)
        if title is None:
            messagebox.showerror("Command failed", message)
            return
        existing = getattr(self, "_command_error", None)
        if existing is not None:
            existing._close()
        self._command_error = CommandErrorDialog(
            self, title, message, radio.repair_commands(message))

    # -- device management ------------------------------------------------
    def _on_tree_double_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        item = self._row_kind_value(iid)
        if item is not None and item[0] == "bulb":
            self.open_bulbs_dialog(int(item[1]))
        else:
            self.rename_selected()

    def add_device(self) -> None:
        # Always offer both device types, regardless of what is selected in
        # the table or which kinds are already configured.
        self._show_add_menu()

    def _show_add_menu(self) -> None:
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="Tuya plug…", command=self.open_pair_dialog)
        menu.add_command(label="Mesh bulb…", command=self.open_provision_bulb)
        try:
            x = self.add_button.winfo_rootx()
            y = (self.add_button.winfo_rooty()
                 + self.add_button.winfo_height())
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def open_pair_dialog(self) -> None:
        if not self.radio_ok:
            messagebox.showerror(
                "Bluetooth unavailable",
                self.radio_message + "\n\n“Save with factory key” can still "
                "register a device if you know its MAC, but sending requires "
                "the radio.")
        PairDialog(self)
        self._refresh_table()

    def open_provision_bulb(self) -> None:
        if not (self.is_service_mode() and self.radio_ok):
            messagebox.showerror(
                "Service required",
                "Start the background service before adding a mesh bulb; "
                "it owns the mesh keys and the radio.")
            return
        if self._busy:
            messagebox.showinfo("Please wait",
                                "A radio action is still running.")
            return
        ProvisionBulbDialog(self, self)

    def rename_selected(self) -> None:
        rows = self._selected_rows()
        if not rows:
            messagebox.showinfo("No selection", "Select a device first.")
            return
        kind, value = rows[0]
        if kind == "bulb":
            self._rename_bulb(int(value))
            return
        device = self.store.get(value)
        if device is None:
            return
        name = simpledialog.askstring(
            "Rename device", "New name:", initialvalue=device.name,
            parent=self)
        if name is None:
            return
        name = name.strip()
        if not name:
            messagebox.showerror("Invalid name", "The name cannot be empty.")
            return
        self.store.upsert(device.mac, name, device.key)
        self.log(f"Renamed {device.display_mac} to “{name}”.")
        self._refresh_table()

    def _rename_bulb(self, unicast: int) -> None:
        if not (self.is_service_mode() and self.radio_ok):
            messagebox.showerror(
                "Service required",
                "Start the background service before renaming a mesh bulb.")
            return
        current = self._bulb_name(unicast)
        name = simpledialog.askstring(
            "Rename bulb", "New name:", initialvalue=current, parent=self)
        if name is None:
            return
        name = name.strip()
        if not name:
            messagebox.showerror("Invalid name", "The name cannot be empty.")
            return
        info = self._service_info or self.service_manager.info()
        if info is None:
            messagebox.showerror("Service required",
                                 "the background service is not running")
            return
        self.begin_busy(f"Renaming {current}…")

        def work():
            try:
                reply = service_client.mesh_rename(info, unicast, name)
                error = ""
            except Exception as exc:
                reply = {}
                error = str(exc) or type(exc).__name__
            self.post(lambda: self._bulb_renamed(
                unicast, name, reply, error))

        threading.Thread(target=work, name="plugbeacon-bulb-rename",
                         daemon=True).start()

    def _bulb_renamed(self, unicast, name, reply, error: str) -> None:
        self.end_busy()
        if error:
            if not self._closing:
                messagebox.showerror("Rename failed", error)
            return
        if "devices" in reply:
            self._mesh_devices = list(reply.get("devices") or [])
        self.log(f"Renamed mesh bulb 0x{unicast:04x} to “{name}”.")
        self._refresh_table()
        self.refresh_mesh(select_unicast=unicast)

    def forget_selected(self) -> None:
        rows = self._selected_rows()
        if not rows:
            messagebox.showinfo("No selection", "Select a device first.")
            return
        plugs = [value for kind, value in rows if kind == "plug"]
        bulbs = [int(value) for kind, value in rows if kind == "bulb"]
        plug_devices = [self.store.get(mac) for mac in plugs]
        plug_devices = [device for device in plug_devices
                        if device is not None]
        if bulbs and not (self.is_service_mode() and self.radio_ok):
            messagebox.showerror(
                "Service required",
                "Start the background service before removing mesh bulbs.")
            return
        lines = [f"• {device.name} ({device.display_mac})"
                 for device in plug_devices]
        lines.extend(f"• {self._bulb_name(unicast)} "
                     f"(0x{unicast:04x})" for unicast in bulbs)
        if not lines:
            return
        if not messagebox.askyesno(
                "Forget device",
                "Remove these devices from this computer?\n\n"
                + "\n".join(lines)
                + "\n\nPlugs keep their keys; re-import the key file or "
                "pair them again to restore control.  Mesh bulbs keep their "
                "mesh keys and can be imported from a backup."):
            return
        for device in plug_devices:
            self.store.remove(device.mac)
            self.log(f"Forgot {device.name} ({device.display_mac}).")
        self._refresh_table()
        if bulbs:
            self._forget_bulbs(bulbs)

    def _forget_bulbs(self, bulbs: list[int]) -> None:
        info = self._service_info or self.service_manager.info()
        if info is None:
            messagebox.showerror(
                "Service required",
                "The background service stopped before the bulbs could be "
                "removed.")
            return
        self.begin_busy(
            f"Forgetting {len(bulbs)} mesh bulb(s)…")

        def work():
            removed = []
            error = ""
            try:
                for unicast in bulbs:
                    reply = service_client.mesh_forget(info, unicast)
                    removed.append(unicast)
                    if "devices" in reply:
                        self.post(lambda devices=reply["devices"]:
                                  self._set_mesh_devices(devices))
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            self.post(lambda: self._bulbs_forgotten(
                removed, error))

        threading.Thread(target=work, name="plugbeacon-bulb-forget",
                         daemon=True).start()

    def _set_mesh_devices(self, devices) -> None:
        if self._closing:
            return
        self._mesh_devices = list(devices or [])
        self._refresh_table()

    def _bulbs_forgotten(self, removed: list[int], error: str) -> None:
        self.end_busy()
        for unicast in removed:
            self.log(f"Forgot mesh bulb 0x{unicast:04x}.")
        if error and not self._closing:
            messagebox.showerror("Forget failed", error)
        self.refresh_mesh()

    # -- export / import --------------------------------------------------
    def export_devices(self) -> None:
        """Export plug keys, a bulb backup, or the whole mesh."""
        rows = self._selected_rows()
        kinds = {kind for kind, _value in rows}
        if kinds == {"plug"}:
            self._export_plugs([value for kind, value in rows])
            return
        if kinds == {"bulb"}:
            self._export_bulbs([int(value) for kind, value in rows])
            return
        if kinds:
            # Mixed selection: let the user choose which type to export.
            self._show_export_menu()
            return
        have_plugs = bool(self.store.devices)
        have_bulbs = bool(self._mesh_devices)
        if have_plugs and have_bulbs:
            self._show_export_menu()
        elif have_bulbs:
            self._export_bulbs([])
        elif have_plugs:
            self._export_plugs([])
        else:
            if self.is_service_mode():
                text = "There are no devices to export."
            else:
                text = ("There are no plug keys to export. Start the "
                        "background service to export mesh bulbs.")
            messagebox.showinfo("Nothing to export", text)

    def _show_export_menu(self) -> None:
        rows = self._selected_rows()
        plugs = [value for kind, value in rows if kind == "plug"]
        bulbs = [int(value) for kind, value in rows if kind == "bulb"]
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="Plug key file…",
                         command=lambda: self._export_plugs(plugs))
        label = "Bulb backup…" if len(bulbs) == 1 else "Whole mesh backup…"
        menu.add_command(label=label,
                         command=lambda: self._export_bulbs(bulbs))
        try:
            x = self.export_button.winfo_rootx()
            y = (self.export_button.winfo_rooty()
                 + self.export_button.winfo_height())
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _export_plugs(self, macs) -> None:
        if not self.store.devices:
            messagebox.showinfo(
                "No plugs", "There are no plug keys to export.")
            return
        macs = [str(mac) for mac in macs]
        if not macs:
            macs = list(self.store.devices)
        path = filedialog.asksaveasfilename(
            parent=self, title="Export plug keys",
            defaultextension=".json", initialfile="plugbeacon-keys.json",
            filetypes=[("PlugBeacon key file", "*.json"),
                       ("All files", "*")])
        if not path:
            return
        try:
            count = self.store.export_file(path, macs=macs)
        except OSError as exc:
            messagebox.showerror("Export failed", str(exc))
            return
        self.log(f"Exported {count} plug key(s) to {path}.")
        messagebox.showwarning(
            "Keys exported",
            f"{count} plug key(s) written to:\n{path}\n\n"
            "This file contains secret keys. Keep it private and import it "
            "only on your own computers.")

    def _export_bulbs(self, unicasts) -> None:
        if not self._mesh_devices:
            messagebox.showinfo(
                "No bulbs", "There are no mesh bulbs to export.")
            return
        if not (self.is_service_mode() and self.radio_ok):
            messagebox.showerror(
                "Service required",
                "Start the background service before exporting mesh keys.")
            return
        info = self._service_info or self.service_manager.info()
        if info is None:
            messagebox.showerror(
                "Service required", "the background service is not running")
            return
        if self._busy:
            messagebox.showinfo(
                "Please wait", "A radio action is still running.")
            return
        unicasts = sorted({int(value) for value in unicasts})
        if len(unicasts) == 1:
            kind = "bulb"
            unicast = unicasts[0]
            default = f"plugbeacon-bulb-{unicast:04x}.json"
            title = "Export bulb backup"
        else:
            kind = "mesh"
            unicast = None
            default = "plugbeacon-mesh-backup.json"
            title = "Export mesh backup"
        path = filedialog.asksaveasfilename(
            parent=self, title=title, defaultextension=".json",
            initialfile=default,
            filetypes=[("JSON backup", "*.json"), ("All files", "*.*")])
        if not path:
            return
        self.begin_busy("Writing the mesh backup…")

        def work():
            try:
                reply = service_client.mesh_export(
                    info, path, kind=kind, unicast=unicast)
                error = ""
            except Exception as exc:
                reply = {}
                error = str(exc) or type(exc).__name__
            self.post(lambda: self._mesh_exported(reply, path, error))

        threading.Thread(target=work, name="plugbeacon-mesh-export",
                         daemon=True).start()

    def _mesh_exported(self, reply: dict, path: str, error: str) -> None:
        self.end_busy()
        if self._closing:
            return
        if error:
            messagebox.showerror("Export failed", error)
            return
        summary = reply.get("summary") or f"Exported to {path}."
        self.log(summary)
        messagebox.showwarning(
            "Mesh backup written",
            f"{summary}\n\nThe backup contains secret mesh keys. Keep it "
            "private and import it only on your own computers.")

    def import_devices(self) -> None:
        path = filedialog.askopenfilename(
            parent=self, title="Import devices",
            filetypes=[("JSON backup", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            kind = self._detect_backup_kind(path)
        except ValueError as exc:
            messagebox.showerror("Import failed", str(exc))
            return
        if kind == "mesh":
            self._import_mesh_backup(path)
        elif kind == "plugs":
            self._import_plug_keys(path)
        else:
            messagebox.showerror(
                "Unknown backup",
                f"{path} is not a PlugBeacon key file or a mesh backup.")

    @staticmethod
    def _detect_backup_kind(path: str) -> str:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except OSError as exc:
            raise ValueError(f"cannot read {path}: {exc}") from exc
        except ValueError as exc:
            raise ValueError(f"{path} is not valid JSON: {exc}") from exc
        if isinstance(data, dict):
            fmt = str(data.get("format") or "")
            if fmt == "bulbctl-config":
                return "mesh"
            if fmt == "plugbeacon-keys":
                return "plugs"
            if isinstance(data.get("mesh"), dict):
                return "mesh"
            if isinstance(data.get("devices"), list):
                return "plugs"
        elif isinstance(data, list):
            return "plugs"
        return ""

    def _import_plug_keys(self, path: str) -> None:
        try:
            added, updated, skipped = self.store.import_file(path)
        except (OSError, ValueError) as exc:
            messagebox.showerror("Import failed", str(exc))
            return
        self.log(
            f"Imported from {path}: {added} added, {updated} updated, "
            f"{skipped} skipped.")
        self._refresh_table()
        messagebox.showinfo(
            "Import complete",
            f"Added: {added}\nUpdated: {updated}\nSkipped: {skipped}")

    def _import_mesh_backup(self, path: str) -> None:
        if not (self.is_service_mode() and self.radio_ok):
            messagebox.showerror(
                "Service required",
                "Start the background service before importing a mesh "
                "backup.")
            return
        info = self._service_info or self.service_manager.info()
        if info is None:
            messagebox.showerror(
                "Service required", "the background service is not running")
            return
        if self._busy:
            messagebox.showinfo(
                "Please wait", "A radio action is still running.")
            return
        answer = messagebox.askyesnocancel(
            "Import mesh backup",
            "Replace the current mesh keys and bulb list with this backup?\n\n"
            "Yes — replace the mesh with the backup.\n"
            "No — merge the backup into the current mesh.\n"
            "Cancel — do not import anything.",
            parent=self)
        if answer is None:
            return
        replace = bool(answer)
        self.begin_busy("Importing the mesh backup…")

        def work():
            try:
                reply = service_client.mesh_import(
                    info, path, replace=replace)
                error = ""
            except Exception as exc:
                reply = {}
                error = str(exc) or type(exc).__name__
            self.post(lambda: self._mesh_imported(reply, error))

        threading.Thread(target=work, name="plugbeacon-mesh-import",
                         daemon=True).start()

    def _mesh_imported(self, reply: dict, error: str) -> None:
        self.end_busy()
        if self._closing:
            return
        if error:
            messagebox.showerror("Import failed", error)
            return
        if "devices" in reply:
            self._mesh_devices = list(reply.get("devices") or [])
        summary = reply.get("summary") or "Mesh backup imported."
        self.log(summary)
        self.refresh_mesh()
        messagebox.showinfo("Mesh backup imported", summary)


def main() -> int:
    store = DeviceStore()
    app = PlugBeaconApp(store)
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
