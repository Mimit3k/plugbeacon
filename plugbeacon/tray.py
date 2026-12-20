"""Optional system-tray indicator for the PlugBeacon service.

The GUI creates a tray icon automatically when ``pystray`` and Pillow are
installed.  The same indicator is also available as ``plugbeacon-tray`` for
people who want to supervise the service without keeping the window open.

The icon is grey while the background service is stopped, green while it is
running, and amber while a start/stop/restart action is in progress.  It is a
white power-button ring with a Bluetooth rune inside it, drawn on a rounded
square in the state colour.

Clicking the icon opens the window and right-clicking opens the menu with
show, start, stop, restart, and quit.  One-click opening needs a desktop
toolkit that reports a primary click: the GTK status icon (used when the
desktop has a classic tray) and the Windows notification area both do.  On
AppIndicator hosts, including Cinnamon, the icon is opened by the panel
itself, so the first menu entry does the same job.  Cinnamon uses
AppIndicator by default because its XEmbed systray applet can lose the
menu's pointer grab.

Both packages are optional: when they are missing the GUI simply logs that the
tray is unavailable and keeps working normally.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading

from plugbeacon import paths
from plugbeacon.service_client import (
    ServiceManager,
    config_dir,
    package_root,
    service_autostart_enabled,
)

TRAY_LOCK_NAME = "tray.lock"

RUNNING_COLOUR = (26, 127, 55, 255)
STOPPED_COLOUR = (136, 136, 136, 255)
BUSY_COLOUR = (179, 89, 0, 255)

_ICON_CACHE: dict[tuple, object] = {}


class TrayUnavailable(RuntimeError):
    """The tray icon cannot be created on this machine."""


class TrayAlreadyRunning(TrayUnavailable):
    """Another PlugBeacon tray icon already holds the single-instance lock."""


# ------------------------------------------------------------------ helpers

def lock_path() -> str:
    return os.path.join(config_dir(), TRAY_LOCK_NAME)


def available() -> tuple[bool, str]:
    """Return ``(True, "")`` when a tray icon can be created."""
    try:
        import pystray  # noqa: F401
    except Exception as exc:  # ImportError or a missing desktop toolkit
        return False, (
            f"the tray icon could not be created ({exc}).\n"
            "It needs pystray, Pillow, and a graphical desktop session.\n"
            "Linux:   sudo apt install python3-pystray\n"
            "Windows: pip install -r requirements-windows.txt")
    try:
        from PIL import Image, ImageDraw  # noqa: F401
    except Exception as exc:
        return False, (
            f"Pillow is not available ({exc}).\n"
            "Install it with your package manager or "
            "'pip install Pillow'.")
    return True, ""


def icon_image(colour: tuple[int, int, int, int] = STOPPED_COLOUR,
               size: int = 128):
    """Draw the PlugBeacon tray icon: a power ring around a Bluetooth rune.

    The finished image is a rounded square filled with a subtle gradient of
    *colour* and a white glyph.  Green, grey, and amber therefore read as
    \"service running\", \"service stopped\", and \"working\" even at the
    small sizes used by panels.
    """
    from PIL import Image, ImageDraw

    colour = tuple(colour)
    size = max(32, int(size))
    key = (colour, size)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached.copy()

    scale = 4  # draw large, then reduce for smooth edges
    pixels = size * scale
    unit = pixels / 256.0
    image = Image.new("RGBA", (pixels, pixels), (0, 0, 0, 0))

    # Rounded background with a gentle vertical gradient.
    top = tuple(min(255, int(channel * 1.22) + 16) for channel in colour[:3])
    bottom = tuple(max(0, int(channel * 0.76)) for channel in colour[:3])
    gradient = Image.new("RGB", (1, pixels))
    gradient_draw = ImageDraw.Draw(gradient)
    for y in range(pixels):
        mix = y / (pixels - 1)
        gradient_draw.point((0, y), tuple(
            round(top[index] + (bottom[index] - top[index]) * mix)
            for index in range(3)))
    gradient = gradient.resize((pixels, pixels))
    mask = Image.new("L", (pixels, pixels), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (unit * 6, unit * 6, pixels - unit * 7, pixels - unit * 7),
        radius=int(unit * 58), fill=255)
    image.paste(gradient, (0, 0), mask)

    draw = ImageDraw.Draw(image)
    white = (255, 255, 255, 255)
    stroke = max(1, int(unit * 13))

    # Power ring: an arc with a gap at the top.
    centre_x, centre_y = unit * 128, unit * 141
    radius = unit * 76
    gap = 58
    draw.arc((centre_x - radius, centre_y - radius,
              centre_x + radius, centre_y + radius),
             start=-90 + gap / 2, end=270 - gap / 2,
             fill=white, width=stroke)

    # The Bluetooth rune sits inside the ring.  Its spine continues upwards
    # through the gap, so the rune doubles as the power symbol's stem.
    rune_x, rune_y, rune_height = unit * 128, unit * 147, unit * 92
    span = rune_height / 20.0
    rune_top = rune_y - 10 * span
    rune_bottom = rune_y + 10 * span
    arm = 7.4 * span
    elbow = 3.0 * span
    draw.line((rune_x, unit * 50, rune_x, rune_top - span * 0.4),
              fill=white, width=stroke)
    rune_paths = (
        ((rune_x, rune_top), (rune_x, rune_bottom)),
        ((rune_x, rune_top), (rune_x + arm, rune_y - elbow),
         (rune_x + elbow, rune_y), (rune_x + arm, rune_y + elbow),
         (rune_x, rune_bottom)),
        ((rune_x, rune_bottom), (rune_x - arm, rune_y + elbow),
         (rune_x - elbow, rune_y), (rune_x - arm, rune_y - elbow),
         (rune_x, rune_top)),
    )
    for points in rune_paths:
        draw.line(points, fill=white, width=stroke, joint="curve")

    finished = image.resize((size, size), Image.LANCZOS)
    _ICON_CACHE[key] = finished
    return finished.copy()


def _x11_tray_available() -> bool:
    """Whether an X11 tray host (XEmbed system tray) owns the selection."""
    if os.name == "nt" or not os.environ.get("DISPLAY"):
        return False
    try:
        import ctypes
        import ctypes.util

        name = ctypes.util.find_library("X11") or "libX11.so.6"
        x11 = ctypes.CDLL(name)
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XGetSelectionOwner.restype = ctypes.c_ulong
        x11.XGetSelectionOwner.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                    ctypes.c_int]
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        display = x11.XOpenDisplay(None)
        if not display:
            return False
        try:
            atom = x11.XInternAtom(display, b"_NET_SYSTEM_TRAY_S0", 0)
            if not atom:
                return False
            return x11.XGetSelectionOwner(display, atom) not in (0, None)
        finally:
            x11.XCloseDisplay(display)
    except Exception:
        return False


def _desktop_is_cinnamon() -> bool:
    """Whether this session is Cinnamon (X11 or Wayland)."""
    for key in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP",
                "DESKTOP_SESSION"):
        if "cinnamon" in os.environ.get(key, "").lower():
            return True
    return False


def preferred_backend() -> str:
    """Pick the pystray backend that gives the best click behaviour.

    ``PLUGBEACON_TRAY_BACKEND`` may be ``auto`` (default), ``gtk``, or
    ``appindicator``.  In auto mode Cinnamon uses the AppIndicator backend:
    it exposes both an XEmbed tray and an AppIndicator host, and its XEmbed
    forwarding is known to lose the right-click menu's pointer grab.  A
    classic X11 tray without AppIndicator support gets the GTK status icon,
    whose primary click activates the default menu item.  Everything else
    (GNOME, Wayland, Windows) keeps the normal pystray backend.
    """
    if os.name == "nt":
        return "default"
    override = (paths.env("TRAY_BACKEND") or "auto").strip().lower()
    if override in ("gtk", "appindicator"):
        return override
    if override in ("default", "pystray"):
        return "default"
    if _desktop_is_cinnamon():
        return "appindicator"
    if _x11_tray_available():
        return "gtk"
    return "default"


def _fix_gtk_popup(backend) -> None:
    """Pass the popup signal's button/time through to ``Gtk.Menu.popup``.

    pystray's GTK backend currently uses button 0 and
    ``Gtk.get_current_event_time()``.  ``Gtk.StatusIcon::popup-menu`` already
    supplies the correct button and timestamp, and the GTK documentation says
    to use them.  Cinnamon's systray applet forwards clicks as synthetic X
    events, where the current event can be stale; the menu then loses its
    pointer grab and closes as soon as the button is released.  Using the
    signal arguments fixes that path without changing any other backend.
    """
    Gtk = getattr(backend, "Gtk", None)
    if Gtk is None:
        return

    def _on_status_icon_popup_menu(self, status_icon, button, activate_time):
        if self._menu_handle:
            self._menu_handle.popup(
                None, None, Gtk.StatusIcon.position_menu,
                self._status_icon, button, activate_time)

    backend.Icon._on_status_icon_popup_menu = _on_status_icon_popup_menu


class _TrayLock:
    """Cross-process lock so only one tray icon is shown at a time."""

    def __init__(self, path: str | None = None):
        self.path = path or lock_path()
        self._handle: int | None = None

    def acquire(self) -> None:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        handle = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                os.write(handle, b"0")
                os.lseek(handle, 0, os.SEEK_SET)
                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(handle)
            raise TrayAlreadyRunning(
                "another PlugBeacon tray icon is already running") from exc
        os.ftruncate(handle, 0)
        os.write(handle, f"{os.getpid()}\n".encode())
        self._handle = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(handle, 0, os.SEEK_SET)
                msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        try:
            os.close(handle)
        except OSError:
            pass
        try:
            os.unlink(self.path)
        except OSError:
            pass


def _launch_gui() -> None:
    """Start the graphical window detached from the tray process."""
    root = package_root()
    environment = os.environ.copy()
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        root + (os.pathsep + existing if existing else ""))

    if os.name == "nt":
        executable = sys.executable
        pythonw = os.path.join(os.path.dirname(executable), "pythonw.exe")
        if os.path.isfile(pythonw):
            executable = pythonw
        command = [executable, "-m", "plugbeacon.gui"]
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        kwargs = {"creationflags": flags}
    else:
        launcher = os.path.join(root, "plugbeacon-gui")
        if os.path.isfile(launcher) and os.access(launcher, os.X_OK):
            command = [launcher]
        else:
            command = [sys.executable, "-m", "plugbeacon.gui"]
        kwargs = {"start_new_session": True}

    subprocess.Popen(
        command, cwd=root, env=environment,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, close_fds=True, **kwargs)


# --------------------------------------------------------------------- tray

class TrayIcon:
    """A pystray icon bound to a :class:`ServiceManager`.

    The GUI passes callbacks so service actions run on the Tk thread (where
    the local radio can be released before the daemon starts).  When no
    callbacks are supplied the icon drives the service directly, which is what
    the standalone ``plugbeacon-tray`` command does.
    """

    def __init__(self, manager: ServiceManager | None = None, *,
                 on_show=None, on_start=None, on_stop=None, on_restart=None,
                 on_quit=None, log=None, poll_interval: float = 2.0,
                 title: str = "PlugBeacon"):
        self.manager = manager or ServiceManager()
        self._on_show = on_show
        self._on_start = on_start
        self._on_stop = on_stop
        self._on_restart = on_restart
        self._on_quit = on_quit
        self._log = log
        self._poll_interval = max(0.5, float(poll_interval))
        self._base_title = title

        self._lock = _TrayLock()
        self._icon = None
        self._backend_name = ""
        self._thread: threading.Thread | None = None
        self._poller: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._busy: str | None = None
        self._running = False
        self._owns_service = False
        self._handoff = False
        self._state_lock = threading.Lock()

    # -- lifecycle -------------------------------------------------------
    def _create_icon(self):
        """Create the pystray icon using the best available backend."""
        import pystray

        backend = pystray
        preferred = preferred_backend()
        if preferred == "gtk":
            try:
                from pystray import _gtk as backend
            except Exception:
                backend = pystray
        elif preferred == "appindicator":
            try:
                from pystray import _appindicator as backend
            except Exception:
                backend = pystray

        # The default backend may still be GTK, for example on Cinnamon when
        # AppIndicator support is missing, so patch the class that is really
        # used rather than only the explicitly selected module.
        if getattr(backend.Icon, "__module__", "") == "pystray._gtk":
            module = sys.modules.get("pystray._gtk")
            if module is not None:
                _fix_gtk_popup(module)

        icon = backend.Icon(
            "plugbeacon", icon_image(STOPPED_COLOUR), self._title(),
            self._menu(pystray))
        self._backend_name = (
            getattr(backend.Icon, "__module__", "")
            or getattr(backend, "__name__", str(backend)))
        self._hook_primary_click(icon)
        return icon

    def _hook_primary_click(self, icon) -> None:
        """Open the window on a primary click where the host supports it.

        Recent libayatana-appindicator versions emit ``activate`` when the
        panel reports a left click.  Older versions do not have the signal;
        there the panel falls back to opening the menu, whose first entry is
        still Show PlugBeacon.
        """
        indicator = getattr(icon, "_appindicator", None)
        if indicator is None:
            return
        try:
            indicator.connect("activate", self._on_primary_click)
        except (TypeError, AttributeError, RuntimeError):
            pass

    def _on_primary_click(self, indicator, x, y) -> None:
        self._handle_show(None, None)

    def start(self) -> None:
        """Create the icon and run its loop in a daemon thread."""
        if self._icon is not None:
            return

        self._lock.acquire()
        try:
            self._icon = self._create_icon()
            if os.name == "nt":
                # pystray's Windows backend spawns its own message-loop thread.
                self._icon.run_detached()
                self._thread = None
            else:
                self._thread = threading.Thread(
                    target=self._icon.run, name="plugbeacon-tray",
                    daemon=True)
                self._thread.start()
        except Exception:
            self._lock.release()
            self._icon = None
            self._thread = None
            raise

        self._stop_event.clear()
        self._poller = threading.Thread(
            target=self._poll_loop, name="plugbeacon-tray-poll", daemon=True)
        self._poller.start()

    def maybe_own_service(self) -> None:
        """Start a service that stops when this standalone tray exits."""
        if not service_autostart_enabled():
            return
        if self.manager.is_running(timeout=0.5):
            return

        def work():
            try:
                self.manager.start(wait=15.0, exit_with_pid=os.getpid())
            except Exception as exc:
                if self._log:
                    self._log(f"Service auto-start failed: {exc}")
            else:
                self._owns_service = True
                if self._log:
                    self._log("Service started; it stops when the tray exits.")
            self.refresh_now()
            self._apply()

        threading.Thread(target=work, name="plugbeacon-tray-autostart",
                         daemon=True).start()

    def run(self) -> None:
        """Run the icon loop in the current (main) thread; blocks."""
        if self._icon is not None:
            return

        self._lock.acquire()
        try:
            self._icon = self._create_icon()
            self._stop_event.clear()
            self._poller = threading.Thread(
                target=self._poll_loop, name="plugbeacon-tray-poll",
                daemon=True)
            self._poller.start()
            # run() is the standalone tray; tie the service to it.  The GUI
            # uses start() and manages the service in PlugBeaconApp instead.
            self.maybe_own_service()
            self._icon.run()
        finally:
            self._stop_event.set()
            self._join(self._poller)
            self._poller = None
            self._icon = None
            self._lock.release()

    def stop(self) -> None:
        """Stop the icon loop and release the single-instance lock."""
        self._stop_event.set()
        icon, self._icon = self._icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
        thread, self._thread = self._thread, None
        self._join(thread)
        poller, self._poller = self._poller, None
        self._join(poller)
        self._lock.release()
        if self._owns_service and not self._handoff:
            self._owns_service = False
            try:
                self.manager.stop(timeout=4.0)
            except Exception:
                pass

    @staticmethod
    def _join(thread: threading.Thread | None, timeout: float = 3.0) -> None:
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def is_alive(self) -> bool:
        """Whether the icon loop is still there to receive menu clicks."""
        if self._icon is None:
            return False
        if self._thread is not None:
            return self._thread.is_alive()
        # Windows runs its own detached message loop.
        return True

    @property
    def backend_name(self) -> str:
        """Short name of the toolkit backend currently in use."""
        return self._backend_name.rsplit(".", 1)[-1] if self._backend_name else ""

    # -- state -----------------------------------------------------------
    def set_busy(self, label: str | None) -> None:
        """Show an amber icon and disable actions while a command runs."""
        self._busy = str(label) if label else None
        self._apply()
        if not label:
            threading.Thread(target=self.refresh_now, daemon=True).start()

    def refresh_now(self) -> None:
        """Probe the service once, in the calling thread."""
        if self._busy:
            return
        try:
            running = self.manager.is_running(timeout=0.6)
        except Exception:
            running = False
        self._set_running(running)

    def notify(self, message: str, title: str | None = None) -> None:
        icon = self._icon
        if icon is None:
            return
        try:
            if getattr(icon, "HAS_NOTIFICATION", False):
                icon.notify(message, title or self._base_title)
        except Exception:
            pass

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            self.refresh_now()
            if self._stop_event.wait(self._poll_interval):
                break

    def _set_running(self, running: bool) -> None:
        with self._state_lock:
            changed = running != self._running
            self._running = bool(running)
        if changed:
            self._apply()

    def _apply(self) -> None:
        icon = self._icon
        if icon is None:
            return
        try:
            icon.icon = icon_image(self._colour())
            icon.title = self._title()
            icon.update_menu()
        except Exception:
            # The icon may be shutting down; nothing useful to do.
            pass

    def _colour(self):
        if self._busy:
            return BUSY_COLOUR
        return RUNNING_COLOUR if self._running else STOPPED_COLOUR

    def _title(self) -> str:
        if self._busy:
            return f"{self._base_title} — {self._busy}"
        if self._running:
            endpoint = self.manager.endpoint()
            if endpoint and endpoint != "not running":
                return f"{self._base_title} — service running ({endpoint})"
            return f"{self._base_title} — service running"
        return f"{self._base_title} — service stopped"

    def _header(self) -> str:
        if self._busy:
            return f"Service: {self._busy}"
        return "Service: running" if self._running else "Service: stopped"

    # -- menu ------------------------------------------------------------
    def _menu(self, pystray):
        return pystray.Menu(
            pystray.MenuItem(lambda item: self._header(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Show PlugBeacon", self._handle_show,
                             default=True),
            pystray.MenuItem("Start service", self._handle_start,
                             enabled=lambda item: self._can_start()),
            pystray.MenuItem("Stop service", self._handle_stop,
                             enabled=lambda item: self._can_stop()),
            pystray.MenuItem("Restart service", self._handle_restart,
                             enabled=lambda item: self._can_restart()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit PlugBeacon", self._handle_quit),
        )

    def _can_start(self) -> bool:
        return self._busy is None and not self._running

    def _can_stop(self) -> bool:
        return self._busy is None and self._running

    def _can_restart(self) -> bool:
        return self._busy is None and self._running

    # -- actions ---------------------------------------------------------
    def _handle_show(self, icon, item) -> None:
        if self._on_show is not None:
            self._on_show()
            return
        # Standalone mode: hand the tray lock to the GUI and exit this icon.
        # Stop a service this tray started so the GUI can own a fresh one;
        # otherwise the service would outlive the GUI again.
        self._handoff = True
        if self._owns_service:
            self._owns_service = False
            try:
                self.manager.stop(timeout=4.0)
            except Exception:
                pass
        self._lock.release()
        try:
            _launch_gui()
        finally:
            self.stop()

    def _handle_start(self, icon, item) -> None:
        self._dispatch("start", self._on_start)

    def _handle_stop(self, icon, item) -> None:
        self._dispatch("stop", self._on_stop)

    def _handle_restart(self, icon, item) -> None:
        self._dispatch("restart", self._on_restart)

    def _handle_quit(self, icon, item) -> None:
        if self._on_quit is not None:
            self._on_quit()
        else:
            self.stop()

    def _dispatch(self, action: str, callback) -> None:
        if callback is not None:
            callback()
        else:
            self._run_action(action)

    def _run_action(self, action: str) -> None:
        with self._state_lock:
            if self._busy is not None:
                return
            self._busy = {
                "start": "starting…",
                "stop": "stopping…",
                "restart": "restarting…",
            }.get(action, action)
        self._apply()

        def work():
            error = ""
            try:
                if action == "stop":
                    self.manager.stop()
                elif action == "restart":
                    self.manager.restart(
                        wait=15.0, exit_with_pid=os.getpid())
                else:
                    self.manager.start(
                        wait=15.0, exit_with_pid=os.getpid())
            except Exception as exc:
                error = str(exc)
            with self._state_lock:
                self._busy = None
            if error:
                if self._log:
                    self._log(f"Service {action} failed: {error}")
                self.notify(error, "PlugBeacon service")
            else:
                self._owns_service = action in ("start", "restart")
                if self._log:
                    past = {"start": "started", "stop": "stopped",
                            "restart": "restarted"}.get(action, action)
                    self._log(f"Service {past} from the tray.")
            self.refresh_now()
            self._apply()

        threading.Thread(target=work, name="plugbeacon-tray-action",
                         daemon=True).start()


# --------------------------------------------------------------------- main

def main() -> int:
    ok, detail = available()
    if not ok:
        print(f"plugbeacon-tray: {detail}", file=sys.stderr)
        return 1
    icon = TrayIcon()
    try:
        icon.run()
    except TrayAlreadyRunning as exc:
        print(f"plugbeacon-tray: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        icon.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
