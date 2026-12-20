"""PlugBeacon background service.

One process owns the radio, runs the weekly scheduler, and serves a tiny
newline-delimited JSON protocol on localhost.  The GUI and ``plugbeacon-ctl``
talk to it instead of opening the WinUSB dongle or the BlueZ adapter
themselves.  systemd / Windows Task Scheduler only need to start (and
supervise) this module:

    python3 -m plugbeacon.service

Schedules live in ``schedules.json`` and are reloaded whenever the file
changes, so the GUI and CLI can edit them without touching the daemon.

Ops: ``ping``, ``status``, ``send``, ``switch``, ``shutdown`` plus the mesh
operations ``mesh_devices``, ``mesh_status``, ``mesh_control``,
``mesh_apply``, ``mesh_scan``, ``mesh_provision``, ``mesh_release``,
``mesh_export``, ``mesh_import``, ``mesh_forget``, ``mesh_controller``,
``mesh_retries`` and ``mesh_retry_cancel``, plus ``retries`` and
``retry_cancel`` for the combined plug-and-bulb retry queue.
A client may subscribe to ``advert`` messages by setting ``subscribe`` in
its hello.

An optional LAN web page (``plugbeacon.webui``) can run in this same process.
It is disabled unless ``web.json`` enables it; a password is optional and
open access is intended only for a trusted LAN.  See the README section
"Control plugs and bulbs from a phone".
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import signal
import socketserver
import sys
import threading
import time
from collections import deque
from datetime import datetime

from plugbeacon.commands import send_switch, target_macs
from plugbeacon.devices import (
    DeviceStore,
    default_config_path,
    format_mac,
    normalize_mac,
)
from plugbeacon.mesh_retry import RetryManager
from plugbeacon import webui
from plugbeacon.schedules import (
    ScheduleStore,
    default_schedule_path,
    describe_targets,
    format_days,
    local_zone,
)
from plugbeacon.service_client import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    LEGACY_PROTOCOLS,
    MAX_LINE,
    PROTOCOL,
    VERSION,
    clear_service_info,
    service_log_path,
    write_service_info,
)
from plugbeacon.transport import TransportError, get_transport


def _process_alive(pid: int) -> bool:
    """Best-effort check that *pid* is still running.

    ``os.kill(pid, 0)`` is safe on POSIX but would terminate the process on
    Windows, where signal 0 is not special.  Use the Win32 API there.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        still_active = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (
            wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(
            process_query_limited_information, False, int(pid))
        if not handle:
            # Access denied means the process exists but belongs to another
            # user; anything else means it is gone.
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    if sys.platform.startswith("linux"):
        # A zombie still answers signal 0 but is no longer running.
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="ascii") as handle:
                state = handle.read().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            pass
        else:
            if state == "Z":
                return False
    return True


def _watch_process(hub: "Hub", pid: int,
                   interval: float = 1.0) -> None:
    """Stop the service when its parent GUI/tray process disappears."""
    while _process_alive(pid):
        time.sleep(interval)
    hub.log(f"parent process {pid} exited; stopping")
    hub.request_shutdown()


def _unicast(value) -> int:
    """Accept a JSON integer, ``"2"`` or ``"0x0002"``."""
    try:
        if isinstance(value, str) and value.strip().lower().startswith("0x"):
            address = int(value.strip(), 16)
        else:
            address = int(value)
    except (TypeError, ValueError):
        raise ValueError("a bulb unicast address is required") from None
    if not 1 <= address <= 0x7FFF:
        raise ValueError("bulb unicast address must be 1..0x7fff")
    return address


def _authenticate(expected: str, supplied: str) -> bool:
    if not expected:
        return True
    return hmac.compare_digest(str(expected), str(supplied))


class Hub:
    """Shared state: radio, clients, device store, and the scheduler."""

    def __init__(self, transport, store_path: str | None = None,
                 schedule_path: str | None = None):
        self.transport = transport
        self.store_path = store_path or default_config_path()
        self.schedule_store = ScheduleStore(schedule_path or default_schedule_path())
        self.clients: set = set()
        self.latest: dict[str, object] = {}
        self.lock = threading.Lock()
        # Re-entrant because switch() releases the mesh link while
        # holding it, then send_switch() acquires it again.
        self.send_lock = threading.RLock()
        self.stop = threading.Event()
        self._scan_stop = threading.Event()
        self._scan_wake = threading.Event()
        self._scan_hold = 0
        self._scan_active = False
        self.started = time.time()
        self.token = ""
        self.radio_ok = False
        self.radio_message = ""
        self.last_sent: dict | None = None
        self.last_error = ""
        self._log_lines: deque[str] = deque(maxlen=200)
        self._log_lock = threading.Lock()
        self._scan_thread = threading.Thread(
            target=self._scan_loop, name="plugbeacon-service-scan",
            daemon=True)
        self.scheduler = Scheduler(self)
        self.server = None
        self._shutdown_started = False
        self._mesh = None
        self._mesh_lock = threading.Lock()
        # One pending retry per device, due once a minute from the schedule
        # trigger that failed.  A newer trigger for the same device replaces
        # it.  Plugs and mesh bulbs use separate queues because their radios
        # and result formats differ, but both are presented together.
        self._mesh_retries = RetryManager(
            self._run_mesh_retry,
            release=lambda reason: self.release_mesh_link(reason),
            log=lambda message: self.log(message),
            name="plugbeacon-mesh-retry",
        )
        self._plug_retries = RetryManager(
            self._run_plug_retry,
            log=lambda message: self.log(message),
            name="plugbeacon-plug-retry",
        )

    # -- logging ---------------------------------------------------------
    def log(self, message: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {message}"
        with self._log_lock:
            self._log_lines.append(line)
        print(line, flush=True)

    def recent_log(self, count: int = 40) -> list[str]:
        with self._log_lock:
            return list(self._log_lines)[-count:]

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        self.radio_ok, self.radio_message = self.transport.available()
        self.log(f"radio: {self.transport.name} — {self.radio_message}")
        if not getattr(self.transport, "can_send", True):
            self.log("radio cannot transmit; scheduled ON/OFF will fail")
        if self.radio_ok:
            self._scan_thread.start()
        self.scheduler.start()
        self._mesh_retries.start()
        self._plug_retries.start()

    def stop_all(self) -> None:
        self.stop.set()
        self._scan_stop.set()
        self._scan_wake.set()
        self.scheduler.stop()
        self._mesh_retries.stop()
        self._plug_retries.stop()
        with self._mesh_lock:
            mesh, self._mesh = self._mesh, None
        if mesh is not None:
            try:
                mesh.stop()
            except Exception as exc:
                self.log(f"mesh shutdown failed: {exc}")
        with self.lock:
            clients = list(self.clients)
            self.clients.clear()
        for client in clients:
            try:
                client.close()
            except Exception:
                pass
        try:
            if self._scan_thread.is_alive():
                self._scan_thread.join(3.0)
        except Exception:
            pass
        try:
            if hasattr(self.transport, "close"):
                self.transport.close()
        except Exception:
            pass
        self.scheduler.join(3.0)

    def request_shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self.stop.set()
        server = self.server
        if server is not None:
            # shutdown() blocks until serve_forever() returns; run it from a
            # helper thread so the handler can flush its response first.
            threading.Thread(target=server.shutdown, daemon=True).start()

    # -- scanning --------------------------------------------------------
    def _scan_loop(self) -> None:
        """Scan only while at least one client is subscribed.

        Headless schedules and the on/off commands transmit raw frames and
        never need discovery.  Running the radio only on demand keeps the
        adapter idle (and quiet) when nobody is watching.
        """
        active = False
        while not self.stop.is_set():
            with self.lock:
                wanted = bool(self.clients) and self._scan_hold == 0
                held = self._scan_hold > 0
            if not wanted:
                if active:
                    if held:
                        self.log("scan paused for a mesh operation")
                    else:
                        self.log("scan paused: no subscribed clients")
                    active = False
                self._scan_wake.wait(1.0)
                self._scan_wake.clear()
                continue
            # add_client() clears _scan_stop; never clear it here, or a
            # removal racing with this check could be lost and leave the
            # radio scanning with no subscribers.
            self._scan_wake.clear()
            with self.lock:
                # Claim the radio under the same lock hold_scan() uses to
                # set its flag, so a mesh scan can never start at the same
                # instant this loop enters transport.scan().
                if self._scan_hold > 0:
                    self._scan_wake.set()
                    continue
                self._scan_active = True
            if not active:
                self.log("scan started: a client subscribed")
                active = True
            try:
                self.transport.scan(self._on_advert, self._scan_stop)
            except Exception as exc:
                self.radio_ok = False
                self.radio_message = str(exc)
                self.log(f"scan error: {exc}")
                self._scan_stop.wait(2.0)
                continue
            finally:
                self._scan_active = False
            if self.stop.is_set() or self._scan_stop.is_set():
                # Intentional pause or shutdown; the next loop decides
                # whether to resume.
                continue
            self.log("scan stopped unexpectedly; restarting")
            self._scan_stop.wait(1.0)

    def hold_scan(self, reason: str) -> None:
        """Stop discovery so a mesh scan or provisioning owns the adapter."""
        with self.lock:
            self._scan_hold += 1
        self._scan_stop.set()
        self._scan_wake.set()
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if not self._scan_active:
                return
            time.sleep(0.05)
        self.log(f"scan did not stop before {reason}; continuing")

    def release_scan_hold(self) -> None:
        with self.lock:
            self._scan_hold = max(0, self._scan_hold - 1)
            resume = self._scan_hold == 0 and bool(self.clients)
        if resume:
            self._scan_stop.clear()
        self._scan_wake.set()

    def _on_advert(self, advert) -> None:
        if not self.radio_ok:
            self.radio_ok = True
        with self.lock:
            if not self.clients:
                # A late advert after the last client left; do not let it
                # linger in the cache.
                return
            self.latest[advert.mac] = advert
            clients = list(self.clients)
        message = {
            "type": "advert",
            "mac": advert.mac,
            "status": advert.status,
            "payload": advert.payload.hex(),
            "rssi": advert.rssi,
            "seen": advert.seen,
        }
        for client in clients:
            if not client.send_json(message):
                self.remove_client(client)

    # -- subscribed clients ---------------------------------------------
    def add_client(self, client) -> None:
        with self.lock:
            self.clients.add(client)
            if self._scan_hold == 0:
                self._scan_stop.clear()
            snapshot = list(self.latest.values())
        # Wake the scan supervisor so discovery starts on the first
        # subscriber instead of at service startup.
        self._scan_wake.set()
        for advert in snapshot:
            client.send_json({
                "type": "advert",
                "mac": advert.mac,
                "status": advert.status,
                "payload": advert.payload.hex(),
                "rssi": advert.rssi,
                "seen": advert.seen,
            })

    def remove_client(self, client) -> None:
        with self.lock:
            if client not in self.clients:
                return
            self.clients.discard(client)
            if not self.clients:
                # Stop discovery and drop cached adverts so a later client
                # does not see stale "last seen" data.
                self.latest.clear()
                self._scan_stop.set()
        self._scan_wake.set()

    # -- commands --------------------------------------------------------
    def fresh_store(self) -> DeviceStore:
        # Preserve the legacy-key migration for the real registry, but never
        # import the legacy key into an explicit/test path.
        if self.store_path == default_config_path():
            return DeviceStore()
        return DeviceStore(self.store_path)

    def release_mesh_link(self, reason: str = "Tuya transmission") -> bool:
        """Free the radio before raw-HCI advertising.

        Some controllers reject ``LE Set Advertising Enable`` with status
        0x0c (Command Disallowed) while a GATT proxy connection is open.  The
        mesh link is not needed for a Tuya send, so drop it first; the next
        mesh operation reconnects lazily.

        Returns ``False`` when a connected link could not be released — the
        caller should then not transmit, because raw advertising would fail
        with a confusing HCI error.
        """
        with self._mesh_lock:
            mesh = self._mesh
        if mesh is None:
            return True
        try:
            if not mesh.info().get("connected"):
                return True
            mesh.release()
        except Exception as exc:
            self.log(f"could not release the mesh link for {reason}: {exc}")
            try:
                return not mesh.info().get("connected")
            except Exception:
                return False
        self.log(f"mesh link released for {reason}")
        return True

    def send_raw(self, frame: bytes, hold: float) -> None:
        with self.send_lock:
            if not self.release_mesh_link("a raw Tuya send"):
                raise TransportError(
                    "the Bluetooth adapter is still busy with a mesh bulb; "
                    "try again in a moment")
            self.transport.send(frame, hold=hold)

    def switch(self, targets, value: int, repeats: int = 6,
               hold: float = 0.4, source: str = "request") -> dict:
        store = self.fresh_store()
        macs = target_macs(store, list(targets or ["*"]))
        if not macs:
            raise TransportError("no matching saved devices")
        with self.send_lock:
            if not self.release_mesh_link("a Tuya switch command"):
                raise TransportError(
                    "the Bluetooth adapter is still busy with a mesh bulb; "
                    "try again in a moment")
            plans = send_switch(self.transport, store, macs, int(value),
                                repeats=int(repeats), hold=float(hold),
                                send_lock=self.send_lock)
        now = time.time()
        self.last_sent = {
            "value": int(value),
            "macs": [device.mac for device, _frames in plans],
            "time": now,
            "source": source,
        }
        self.log(
            f"{source}: sent {'ON' if value else 'OFF'} to {len(plans)} "
            f"device(s) ({describe_targets([device.mac for device, _ in plans])})")
        return {
            "macs": [device.mac for device, _frames in plans],
            "names": [device.name for device, _frames in plans],
            "repeats": int(repeats),
            "value": int(value),
        }

    def switch_scheduled(self, targets, value: int, repeats: int = 6,
                         hold: float = 0.4, source: str = "schedule") -> dict:
        """Run a scheduled plug action and queue per-plug retries.

        Tuya plugs do not acknowledge a command, so a transport error is the
        only failure signal.  Every plug selected by this trigger gets one
        pending retry, due a minute later; a newer trigger replaces it.
        """
        store = self.fresh_store()
        chosen = target_macs(store, list(targets or ["*"]))
        # Canonicalise to the registry's storage form so retries, cancellations
        # and display names all use the same key.
        macs: list[str] = []
        for mac in chosen:
            device = store.get(mac)
            if device is not None and device.mac not in macs:
                macs.append(device.mac)
        if not macs:
            raise TransportError("no matching saved devices")
        guards, triggered_at = self._plug_retries.begin_trigger(macs)
        try:
            result = self.switch(
                macs, value, repeats=repeats, hold=hold, source=source)
        except Exception as exc:
            self._queue_plug_retries(
                guards, value, source, triggered_at, repeats, hold,
                error=str(exc) or type(exc).__name__)
            raise
        outcomes = [{"mac": mac, "ok": True, "error": ""} for mac in macs]
        self._queue_plug_retries(
            guards, value, source, triggered_at, repeats, hold,
            result={"results": outcomes})
        return result

    def _queue_plug_retries(self, guards, value: int, source: str,
                            triggered_at: float, repeats: int, hold: float,
                            *, result=None, error: str = "") -> None:
        queued = self._plug_retries.finish_trigger(
            guards, "on" if value else "off", value, source, triggered_at,
            result=result, error=error,
            params={"repeats": int(repeats), "hold": float(hold)})
        if not queued:
            return
        addresses = ", ".join(format_mac(str(mac)) for mac in queued)
        self.log(
            f"{source}: will retry {addresses} once a minute "
            f"until each plug is sent")

    def _run_plug_retry(self, macs, action: str, value, source: str,
                        guards: dict, params: dict | None = None) -> dict:
        """Apply one plug retry group, re-checking its generation."""
        params = params or {}
        repeats = int(params.get("repeats", 6))
        hold = float(params.get("hold", 0.4))
        with self.send_lock:
            active = self._plug_retries.current(guards)
            store = self.fresh_store()
            # A plug removed while its retry was waiting is dropped by the
            # manager when no outcome is returned for it.
            active = [mac for mac in active if store.get(mac) is not None]
            if not active:
                return {"applied": 0, "results": [], "skipped": True}
            try:
                self.switch(active, value, repeats=repeats, hold=hold,
                            source=source)
            except Exception as exc:
                message = str(exc) or type(exc).__name__
                return {"results": [
                    {"mac": mac, "ok": False, "error": message}
                    for mac in active]}
        return {"results": [
            {"mac": mac, "ok": True, "error": ""} for mac in active]}

    def mesh(self):
        """The lazily-created mesh session (never opened by Tuya requests)."""
        with self._mesh_lock:
            if self._mesh is None:
                from plugbeacon.mesh.session import MeshSession

                self._mesh = MeshSession(log=self.log)
            return self._mesh

    def mesh_apply(self, targets, action: str, value=None,
                   source: str = "request") -> dict:
        """Apply a mesh action to one bulb or every bulb.

        The shared ``send_lock`` is the same lock Tuya sends use, so a
        scheduled bulb command can never overlap an advertising burst.
        """
        with self.send_lock:
            result = self.mesh().apply(targets, action, value)
        self._log_mesh_result(result, action, value, source)
        return result

    def mesh_apply_scheduled(self, targets, action: str, value=None,
                             source: str = "schedule") -> dict:
        """Run a scheduled mesh action and queue per-bulb retries.

        Each bulb that failed the initial attempt gets one pending retry,
        due a minute after this trigger and then once a minute until it
        succeeds.  A newer trigger for the same bulb replaces the pending
        retry; retries for other bulbs are untouched.
        """
        unicasts = self._resolve_mesh_targets(targets)
        guards, triggered_at = self._mesh_retries.begin_trigger(unicasts)
        try:
            result = self.mesh_apply(targets, action, value, source=source)
        except Exception as exc:
            self._queue_mesh_retries(
                guards, action, value, source, triggered_at,
                error=str(exc) or type(exc).__name__)
            raise
        self._queue_mesh_retries(
            guards, action, value, source, triggered_at, result=result)
        return result

    def _queue_mesh_retries(self, guards, action: str, value, source: str,
                            triggered_at: float, *, result=None,
                            error: str = "") -> None:
        queued = self._mesh_retries.finish_trigger(
            guards, action, value, source, triggered_at,
            result=result, error=error)
        if not queued:
            return
        addresses = ", ".join(f"0x{unicast:04x}"
                              for unicast in sorted(queued))
        self.log(
            f"{source}: will retry {addresses} once a minute "
            f"until each bulb answers")

    def mesh_apply_guarded(self, unicasts, action: str, value, source: str,
                           guards: dict[int, int]) -> dict:
        """Apply one retry group, re-checking its generation under the lock.

        A newer schedule trigger may have replaced these retries while the
        worker was waiting for the radio.  Returning an empty result for a
        stale bulb tells the retry manager to forget it.
        """
        with self.send_lock:
            active = self._mesh_retries.current(guards)
            if not active:
                return {"applied": 0, "results": [], "skipped": True}
            targets = [f"0x{unicast:04x}" for unicast in active]
            result = self.mesh().apply(targets, action, value)
        self._log_mesh_result(result, action, value, source)
        return result

    def _run_mesh_retry(self, unicasts, action: str, value, source: str,
                        guards: dict[int, int]) -> dict:
        return self.mesh_apply_guarded(
            unicasts, action, value, source, guards)

    def _resolve_mesh_targets(self, targets) -> list[int]:
        """Expand schedule target notation into known bulb addresses."""
        devices = self.mesh().devices()
        known = {int(item["unicast"]) for item in devices}
        if isinstance(targets, str):
            items = [targets]
        else:
            items = [str(item) for item in (targets or ["*"])]
        if not items or "*" in items:
            return sorted(known)
        resolved: list[int] = []
        for text in items:
            try:
                unicast = (int(text, 16) if text.lower().startswith("0x")
                           else int(text, 10))
            except (TypeError, ValueError):
                continue
            if unicast in known and unicast not in resolved:
                resolved.append(unicast)
        return resolved

    def _log_mesh_result(self, result: dict, action: str, value,
                         source: str) -> None:
        applied = int(result.get("applied") or 0)
        results = list(result.get("results") or [])
        total = len(results)
        self.log(
            f"{source}: {self._mesh_action_text(action, value)} -> "
            f"{applied}/{total} bulb(s)")
        for item in results:
            if item.get("ok"):
                continue
            unicast = item.get("unicast")
            name = item.get("name") or (
                f"0x{int(unicast):04x}" if unicast is not None else "unknown")
            self.log(
                f"{source}: {name} failed: "
                f"{item.get('error') or 'no answer'}")

    def mesh_scan(self, seconds: float = 10.0) -> dict:
        """Listen for unprovisioned bulbs without holding the radio."""
        seconds = max(3.0, min(30.0, float(seconds)))
        with self.send_lock:
            self.hold_scan("scanning for unprovisioned bulbs")
            try:
                return self.mesh().scan(seconds)
            finally:
                self.release_scan_hold()

    def mesh_provision(self, name: str, uuid: str | None = None) -> dict:
        """Provision one factory-reset bulb and configure its models."""
        name = str(name or "Bulb").strip() or "Bulb"
        with self.send_lock:
            self.hold_scan("provisioning a new bulb")
            try:
                result = self.mesh().provision(name, uuid=uuid)
            finally:
                self.release_scan_hold()
        self.log(
            f"added mesh bulb {result.get('name') or name!r} at "
            f"0x{int(result.get('unicast') or 0):04x}")
        return result

    def mesh_forget(self, unicast: int) -> dict:
        """Forget a bulb and drop any scheduled retries aimed at it."""
        result = self.mesh().forget(unicast)
        self._mesh_retries.cancel([unicast])
        return result

    def mesh_import(self, path: str, replace: bool = False) -> dict:
        """Import a mesh backup; a replacement drops all pending retries."""
        result = self.mesh().import_package(path, replace=replace)
        if replace:
            self._mesh_retries.cancel_all()
        return result

    def mesh_retries(self) -> dict:
        """List the pending scheduled retries, earliest first."""
        items = self._mesh_retries.snapshot()
        names: dict[int, str] = {}
        try:
            mesh = self.mesh()
            if mesh.info().get("started"):
                for device in mesh.devices():
                    try:
                        unicast = int(device["unicast"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    names[unicast] = str(device.get("name") or "")
        except Exception:
            # Names are cosmetic; the queue is still useful without them.
            pass
        now = time.time()
        for item in items:
            unicast = int(item["unicast"])
            target = f"0x{unicast:04x}"
            item["target"] = target
            item["name"] = names.get(unicast) or target
            due_in = float(item.get("due_in") or 0.0)
            item["next_at"] = time.strftime(
                "%H:%M:%S", time.localtime(now + due_in))
            try:
                item["action_text"] = self._mesh_action_text(
                    str(item.get("action") or ""), item.get("value"))
            except (TypeError, ValueError):
                item["action_text"] = str(item.get("action") or "")
        return {"retries": items, "count": len(items)}

    def mesh_retry_cancel(self, unicast: int | None = None) -> dict:
        """Cancel one pending retry, or every pending retry."""
        if unicast is None:
            removed = self._mesh_retries.cancel_all()
        else:
            removed = self._mesh_retries.cancel([int(unicast)])
        if removed:
            noun = "retry" if removed == 1 else "retries"
            self.log(f"cancelled {removed} pending mesh {noun}")
        reply = self.mesh_retries()
        reply["cancelled"] = removed
        return reply

    def scheduled_retries(self) -> dict:
        """List every pending scheduled retry, plugs and bulbs together."""
        items: list[dict] = []
        mesh = self.mesh_retries()
        for entry in mesh.get("retries") or []:
            item = dict(entry)
            item["kind"] = "mesh"
            item["key"] = int(item.get("unicast"))
            items.append(item)

        now = time.time()
        store = self.fresh_store()
        for entry in self._plug_retries.snapshot():
            mac = str(entry.get("key") or "")
            target = format_mac(mac) if mac else ""
            device = store.get(mac)
            due_in = float(entry.get("due_in") or 0.0)
            action = str(entry.get("action") or "")
            item = dict(entry)
            item["kind"] = "plug"
            item["target"] = target
            item["name"] = device.name if device is not None else target
            item["next_at"] = time.strftime(
                "%H:%M:%S", time.localtime(now + due_in))
            item["action_text"] = (
                "ON" if action == "on" else
                "OFF" if action == "off" else action.upper())
            items.append(item)

        items.sort(key=lambda item: (float(item.get("due_in") or 0.0),
                                     str(item.get("kind") or ""),
                                     str(item.get("target") or "")))
        return {"retries": items, "count": len(items)}

    def retry_cancel(self, kind: str | None = None,
                     target=None) -> dict:
        """Cancel pending retries by device type, or every pending retry."""
        removed = 0
        if kind is None and target is None:
            removed = (self._mesh_retries.cancel_all()
                       + self._plug_retries.cancel_all())
        elif kind == "mesh":
            if target is None:
                removed = self._mesh_retries.cancel_all()
            else:
                if isinstance(target, int):
                    unicast = target
                else:
                    text = str(target).strip()
                    unicast = (int(text, 16) if text.lower().startswith("0x")
                               else int(text, 10))
                removed = self._mesh_retries.cancel([unicast])
        elif kind == "plug":
            if target is None:
                removed = self._plug_retries.cancel_all()
            else:
                removed = self._plug_retries.cancel(
                    [normalize_mac(str(target))])
        else:
            raise ValueError("kind must be mesh or plug")
        if removed:
            noun = "retry" if removed == 1 else "retries"
            self.log(f"cancelled {removed} pending scheduled {noun}")
        reply = self.scheduled_retries()
        reply["cancelled"] = removed
        return reply

    @staticmethod
    def _mesh_action_text(action: str, value=None) -> str:
        if action == "multi":
            if not isinstance(value, (list, tuple)):
                return "multiple bulb settings"
            parts = []
            for step in value:
                if not isinstance(step, dict):
                    continue
                text = Hub._mesh_action_text(
                    str(step.get("action") or ""), step.get("value"))
                if text:
                    parts.append(text)
            return " + ".join(parts) or "multiple bulb settings"
        if action == "level":
            return f"{int(value)}%"
        if action == "temperature":
            return f"{int(value)} K"
        if action == "colour":
            return str(value)
        return str(action).upper()

    def mesh_info(self) -> dict:
        with self._mesh_lock:
            mesh = self._mesh
        if mesh is not None:
            return mesh.info()
        from plugbeacon.mesh.session import mesh_state_path

        return {
            "path": str(mesh_state_path()),
            "available": None,
            "started": False,
            "error": "",
            "legacy_import": "",
            "bulbs": 0,
            "controller": None,
            "connected": False,
        }

    def status(self) -> dict:
        now = time.time()
        store = self.fresh_store()
        schedules = []
        next_runs = self.scheduler.next_runs()
        for schedule in self.schedule_store.all():
            item = schedule.to_json()
            item["days_text"] = format_days(schedule.days)
            item["targets_text"] = describe_targets(schedule.targets)
            item["action_text"] = schedule.describe_action()
            candidate = next_runs.get(schedule.id)
            item["next"] = candidate.isoformat() if candidate else None
            schedules.append(item)
        return {
            "pid": os.getpid(),
            "protocol": PROTOCOL,
            "version": VERSION,
            "started": self.started,
            "uptime": now - self.started,
            "clock": datetime.now(local_zone()).isoformat(),
            "radio": self.transport.name,
            "radio_ok": self.radio_ok,
            "radio_message": self.radio_message,
            "can_send": bool(getattr(self.transport, "can_send", True)),
            "endpoint": self.server.server_address if self.server else None,
            "clients": len(self.clients),
            "devices": len(store.devices),
            "schedules": schedules,
            "last_sent": self.last_sent,
            "last_error": self.last_error,
            "log": service_log_path(),
            "recent": self.recent_log(),
            "mesh": self.mesh_info(),
        }


class Scheduler(threading.Thread):
    """Weekly wall-clock scheduler with no catch-up after a restart."""

    def __init__(self, hub: Hub):
        super().__init__(name="plugbeacon-scheduler", daemon=True)
        self.hub = hub
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._next: dict[str, datetime] = {}
        self._snapshots: dict[str, dict] = {}
        self._mtime = self.hub.schedule_store.mtime()
        self._reset(reload=False)

    def stop(self) -> None:
        self._stop.set()

    def _reset(self, reload: bool = True) -> None:
        now = datetime.now(local_zone())
        with self._lock:
            old_next = dict(self._next)
            old_snapshots = dict(self._snapshots)
            next_runs = {}
            snapshots = {}
            for schedule in self.hub.schedule_store.all():
                snapshot = schedule.to_json()
                snapshots[schedule.id] = snapshot
                if not schedule.enabled:
                    continue
                candidate = None
                # On a file reload, keep a run that is already due for an
                # unchanged rule.  Otherwise saving an unrelated schedule at
                # exactly 07:00 could silently skip the 07:00 rule.
                if (reload and old_snapshots.get(schedule.id) == snapshot):
                    candidate = old_next.get(schedule.id)
                    if candidate is not None:
                        late = (now - candidate).total_seconds()
                        if late > schedule.grace_minutes * 60:
                            candidate = None
                if candidate is None:
                    candidate = schedule.next_after(now)
                if candidate is not None:
                    next_runs[schedule.id] = candidate
            self._next = next_runs
            self._snapshots = snapshots

    def next_runs(self) -> dict[str, datetime]:
        with self._lock:
            return dict(self._next)

    def _reload_if_changed(self) -> None:
        mtime = self.hub.schedule_store.mtime()
        if mtime == self._mtime:
            return
        self._mtime = mtime
        self.hub.schedule_store.load()
        self._reset()
        self.hub.log(
            f"schedules reloaded ({len(self.hub.schedule_store.all())} rule(s))")

    def run(self) -> None:
        while not self._stop.wait(1.0):
            try:
                self._tick()
            except Exception as exc:  # a bad rule must not kill the thread
                self.hub.last_error = str(exc)
                self.hub.log(f"scheduler error: {exc}")

    def _tick(self) -> None:
        self._reload_if_changed()
        now = datetime.now(local_zone())
        for schedule in self.hub.schedule_store.all():
            if not schedule.enabled:
                with self._lock:
                    self._next.pop(schedule.id, None)
                continue
            with self._lock:
                candidate = self._next.get(schedule.id)
            if candidate is None:
                candidate = schedule.next_after(now)
                with self._lock:
                    if candidate is None:
                        self._next.pop(schedule.id, None)
                    else:
                        self._next[schedule.id] = candidate
                continue
            if now < candidate:
                continue
            late = (now - candidate).total_seconds()
            if late <= schedule.grace_minutes * 60:
                if schedule.kind == "mesh":
                    self._start_mesh_run(schedule)
                else:
                    try:
                        self.hub.switch_scheduled(
                            schedule.targets,
                            schedule.plug_value,
                            repeats=schedule.repeats,
                            hold=schedule.hold,
                            source=f"schedule “{schedule.name}”")
                    except Exception as exc:
                        self.hub.last_error = str(exc)
                        self.hub.log(
                            f"schedule “{schedule.name}” failed: {exc}")
            else:
                self.hub.log(
                    f"schedule “{schedule.name}” skipped: "
                    f"{late / 60:.0f} min late")
            with self._lock:
                following = schedule.next_after(now)
                if following is None:
                    self._next.pop(schedule.id, None)
                else:
                    self._next[schedule.id] = following

    def _start_mesh_run(self, schedule) -> None:
        """Run a mesh schedule without blocking the one-second tick.

        The GATT proxy link is released when the run finishes, so an
        unattended service does not hold the radio open between scheduled
        events.  The next mesh operation reconnects lazily.
        """
        source = f"schedule “{schedule.name}”"

        def work():
            try:
                action, value = schedule.scheduled_action()
                self.hub.mesh_apply_scheduled(
                    schedule.targets, action, value, source=source)
            except Exception as exc:
                self.hub.last_error = str(exc)
                self.hub.log(f"{source} failed: {exc}")
            finally:
                try:
                    self.hub.release_mesh_link("a scheduled mesh run")
                except Exception as exc:
                    self.hub.log(
                        f"{source}: could not release the mesh link: {exc}")

        threading.Thread(target=work, name="plugbeacon-schedule-mesh",
                         daemon=True).start()


class _Handler(socketserver.StreamRequestHandler):
    def setup(self) -> None:
        super().setup()
        self._write_lock = threading.Lock()
        self._subscribed = False

    def send_json(self, message: dict) -> bool:
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode()
        with self._write_lock:
            try:
                self.wfile.write(data)
                self.wfile.flush()
                return True
            except (OSError, ValueError):
                return False

    def _reply(self, request_id, ok: bool, **fields) -> None:
        payload = {"type": "response", "id": request_id, "ok": bool(ok)}
        payload.update(fields)
        self.send_json(payload)

    def handle(self) -> None:
        hub = self.server.hub
        try:
            line = self.rfile.readline(MAX_LINE)
            if not line:
                return
            hello = json.loads(line)
        except (OSError, ValueError):
            return
        if hello.get("protocol") not in (PROTOCOL, *LEGACY_PROTOCOLS):
            self.send_json({"type": "hello", "ok": False,
                            "error": "protocol mismatch"})
            return
        if not _authenticate(hub.token, str(hello.get("token") or "")):
            self.send_json({"type": "hello", "ok": False,
                            "error": "bad token"})
            return
        self.send_json({
            "type": "hello",
            "ok": True,
            "version": VERSION,
            "pid": os.getpid(),
            "protocol": PROTOCOL,
            "radio": hub.transport.name,
        })
        if hello.get("subscribe"):
            self._subscribed = True
            hub.add_client(self)

        while not hub.stop.is_set():
            try:
                line = self.rfile.readline(MAX_LINE)
            except (OSError, ValueError):
                break
            if not line:
                break
            try:
                message = json.loads(line)
            except ValueError:
                self._reply(None, False, error="invalid JSON")
                continue
            request_id = message.get("id")
            op = str(message.get("op") or "")
            try:
                if op == "ping":
                    self._reply(request_id, True, pong=time.time(),
                                version=VERSION, radio=hub.transport.name,
                                pid=os.getpid())
                elif op == "status":
                    self._reply(request_id, True, **hub.status())
                elif op == "send":
                    frame = bytes.fromhex(str(message.get("frame") or ""))
                    if len(frame) != 31:
                        raise ValueError("frame must be 31 bytes")
                    hold = float(message.get("hold", 0.4))
                    if not 0.05 <= hold <= 5.0:
                        raise ValueError("hold must be 0.05..5 seconds")
                    hub.send_raw(frame, hold)
                    self._reply(request_id, True)
                elif op == "switch":
                    result = hub.switch(
                        message.get("targets") or ["*"],
                        int(message.get("value")),
                        repeats=int(message.get("repeats", 6)),
                        hold=float(message.get("hold", 0.4)),
                        source="request")
                    self._reply(request_id, True, **result)
                elif op == "mesh_devices":
                    self._reply(request_id, True,
                                devices=hub.mesh().devices(),
                                mesh=hub.mesh().info())
                elif op == "mesh_status":
                    unicast = _unicast(message.get("unicast"))
                    self._reply(request_id, True,
                                **hub.mesh().status(unicast))
                elif op == "mesh_control":
                    unicast = _unicast(message.get("unicast"))
                    action = str(message.get("action") or "")
                    with hub.send_lock:
                        result = hub.mesh().control(
                            unicast, action, message.get("value"))
                    self._reply(request_id, True, **result)
                elif op == "mesh_apply":
                    result = hub.mesh_apply(
                        message.get("targets") or ["*"],
                        str(message.get("action") or ""),
                        message.get("value"),
                        source="request")
                    self._reply(request_id, True, **result)
                elif op == "mesh_scan":
                    self._reply(request_id, True, **hub.mesh_scan(
                        float(message.get("seconds", 10.0))))
                elif op == "mesh_provision":
                    result = hub.mesh_provision(
                        str(message.get("name") or "Bulb"),
                        message.get("uuid") or None)
                    self._reply(request_id, True, **result)
                elif op == "mesh_release":
                    self._reply(request_id, True, mesh=hub.mesh().release())
                elif op == "mesh_export":
                    result = hub.mesh().export(
                        str(message.get("path") or ""),
                        kind=str(message.get("kind") or "mesh"),
                        unicast=(_unicast(message["unicast"])
                                 if message.get("unicast") is not None
                                 else None))
                    self._reply(request_id, True, **result)
                elif op == "mesh_import":
                    result = hub.mesh_import(
                        str(message.get("path") or ""),
                        replace=bool(message.get("replace")))
                    self._reply(request_id, True, **result)
                elif op == "mesh_forget":
                    unicast = _unicast(message.get("unicast"))
                    result = hub.mesh_forget(unicast)
                    self._reply(request_id, True, **result)
                elif op == "mesh_retries":
                    self._reply(request_id, True, **hub.mesh_retries())
                elif op == "mesh_retry_cancel":
                    value = message.get("unicast")
                    unicast = _unicast(value) if value is not None else None
                    self._reply(request_id, True,
                                **hub.mesh_retry_cancel(unicast))
                elif op == "retries":
                    self._reply(request_id, True, **hub.scheduled_retries())
                elif op == "retry_cancel":
                    self._reply(
                        request_id, True,
                        **hub.retry_cancel(
                            message.get("kind") or None,
                            message.get("target")))
                elif op == "mesh_rename":
                    unicast = _unicast(message.get("unicast"))
                    result = hub.mesh().rename(
                        unicast, str(message.get("name") or ""))
                    self._reply(request_id, True, **result)
                elif op == "mesh_controller":
                    result = hub.mesh().set_controller(
                        message.get("address"))
                    self._reply(request_id, True, **result)
                elif op == "shutdown":
                    self._reply(request_id, True)
                    hub.request_shutdown()
                    return
                else:
                    raise ValueError(f"unknown op: {op!r}")
            except Exception as exc:
                hub.last_error = str(exc)
                hub.log(f"{op or 'request'} failed: {exc}")
                self._reply(request_id, False, error=str(exc))

    def finish(self) -> None:
        hub = getattr(self.server, "hub", None)
        if hub is not None:
            hub.remove_client(self)
        try:
            super().finish()
        except (OSError, ValueError):
            pass


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="PlugBeacon background radio + schedule service")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help=f"bind address (default {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"TCP port (default {DEFAULT_PORT})")
    parser.add_argument("--token", default="",
                        help="shared token (generated if omitted)")
    parser.add_argument("--adapter", default="",
                        help="Linux BlueZ adapter, e.g. hci0")
    parser.add_argument("--devices", default="",
                        help="alternate devices.json (testing)")
    parser.add_argument("--schedules", default="",
                        help="alternate schedules.json")
    parser.add_argument("--exit-with-pid", type=int, default=0,
                        help="stop when this parent process exits "
                             "(used by the GUI/tray)")
    parser.add_argument("--no-web", action="store_true",
                        help="do not start the optional LAN web interface")
    args = parser.parse_args(argv)

    token = args.token or secrets.token_hex(16)
    try:
        transport = get_transport()
    except Exception as exc:
        print(f"cannot select a radio backend: {exc}", flush=True)
        return 1
    if args.adapter and hasattr(transport, "adapter_name"):
        transport.adapter_name = args.adapter

    hub = Hub(transport, store_path=args.devices or None,
              schedule_path=args.schedules or None)
    hub.token = token
    try:
        server = _Server((args.host, int(args.port)), _Handler)
    except OSError as exc:
        print(f"cannot bind {args.host}:{args.port}: {exc}", flush=True)
        print("another service may already be running; stop it first "
              "(./plugbeacon-ctl service stop, pkill -f globeplug.service, "
              "or pkill -f plugbeacon.service).", flush=True)
        return 1
    server.hub = hub
    hub.server = server
    info = {
        "protocol": PROTOCOL,
        "version": VERSION,
        "host": args.host,
        "port": int(args.port),
        "token": token,
        "pid": os.getpid(),
        "started": time.time(),
        "log": service_log_path(),
        "python": os.path.abspath(sys.executable),
    }
    try:
        write_service_info(info)
    except OSError as exc:
        print(f"cannot write service.json: {exc}", flush=True)
        server.server_close()
        return 1
    if args.host not in ("127.0.0.1", "::1", "localhost"):
        hub.log(f"warning: listening on {args.host}; the protocol is not encrypted")

    def _signal(_signum, _frame):
        hub.request_shutdown()

    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        value = getattr(signal, name, None)
        if value is not None:
            try:
                signal.signal(value, _signal)
            except (ValueError, OSError):
                pass

    hub.start()
    if args.exit_with_pid > 0:
        hub.log(f"will stop when parent process {args.exit_with_pid} exits")
        threading.Thread(
            target=_watch_process, args=(hub, args.exit_with_pid),
            name="plugbeacon-parent-watch", daemon=True).start()

    web_server = None
    if not args.no_web:
        web_config = webui.load_config()
        if web_config.get("enabled"):
            try:
                web_server = webui.WebServer(hub, web_config).start()
                urls = web_server.urls()
                address = (urls[0] if urls
                           else f"port {web_server.port}")
                hub.log(f"web interface ready at {address}")
                if not web_config.get("password_hash"):
                    hub.log("warning: the web interface has no password; "
                            "anyone on the LAN can control devices")
            except Exception as exc:
                hub.log(f"web interface could not start: {exc}")

    hub.log(f"service ready on {args.host}:{args.port} (pid {os.getpid()})")
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        if web_server is not None:
            web_server.stop()
        hub.stop_all()
        server.server_close()
        clear_service_info(token=token)
        hub.log("service stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
