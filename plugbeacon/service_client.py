"""Client side of the PlugBeacon background service.

The service owns the radio, runs the scheduler, and listens on a local TCP
port.  This module provides:

* :class:`ServiceManager` — read ``service.json``, start/stop/restart the
  daemon, ping it, and tail its log;
* :class:`ServiceTransport` — a transport-compatible object the GUI can use
  for scanning and high-level switching;
* helpers shared with :mod:`plugbeacon.service`.

The service is deliberately small and local: the default bind address is
``127.0.0.1`` and every request must present the per-run token stored in
``service.json`` (mode 0600).
"""
from __future__ import annotations

import json
import importlib.util
import os
import secrets
import select
import socket
import subprocess
import sys
import threading
import time

from plugbeacon import paths
from plugbeacon.transport import Advert

PROTOCOL = "plugbeacon-service"
#: Accepted while a daemon started before the rename is still running.
LEGACY_PROTOCOLS = ("globeplug-service",)
VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766
MAX_LINE = 256 * 1024


class ServiceError(RuntimeError):
    pass


# ------------------------------------------------------------------- paths

def config_dir() -> str:
    return paths.config_dir()


def service_info_path() -> str:
    override = paths.env("SERVICE_INFO")
    if override:
        return override
    return os.path.join(config_dir(), "service.json")


def legacy_service_info_path() -> str:
    """``service.json`` written by the old GlobePlug version, if any."""
    return os.path.join(paths.legacy_config_dir(), "service.json")


def state_dir() -> str:
    return paths.state_dir()


def service_log_path() -> str:
    override = paths.env("SERVICE_LOG")
    if override:
        return override
    return os.path.join(state_dir(), "service.log")


def package_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ------------------------------------------------------------- JSON helpers

def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: str, data: dict) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temporary = path + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                         0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, path)


def read_service_info(path: str | None = None) -> dict | None:
    data = _read_json(path or service_info_path())
    if not data or data.get("protocol") not in (PROTOCOL, *LEGACY_PROTOCOLS):
        return None
    try:
        int(data.get("port"))
    except (TypeError, ValueError):
        return None
    return data


def write_service_info(data: dict, path: str | None = None) -> None:
    _write_json(path or service_info_path(), data)


def _pid_alive(pid) -> bool:
    """Best-effort check; on Windows the file is left in place."""
    if os.name == "nt" or not isinstance(pid, int):
        return True
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def clear_service_info(path: str | None = None, token: str | None = None) -> None:
    """Remove ``service.json``, but never delete another run's info."""
    target = path or service_info_path()
    current = read_service_info(target)
    if token is not None and current and current.get("token") != token:
        return
    try:
        os.unlink(target)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _decode_advert(message: dict) -> Advert | None:
    try:
        payload = bytes.fromhex(str(message.get("payload") or ""))
        status = int(message.get("status") or 0)
        mac = str(message.get("mac") or "").lower()
        rssi = int(message.get("rssi") or 0)
    except (TypeError, ValueError):
        return None
    if len(mac) != 12 or len(payload) < 27:
        return None
    return Advert(mac=mac, status=status, payload=payload[:27], rssi=rssi,
                  seen=float(message.get("seen") or time.time()))


# --------------------------------------------------------------- connection

def _port_in_use(host: str, port: int) -> bool:
    """Whether something already owns *host*:*port*.

    A plain connection test is not enough: a listener whose accept backlog
    is full refuses new connections while still owning the port, so fall
    back to the same bind the daemon will attempt.
    """
    try:
        number = int(port)
    except (TypeError, ValueError):
        return False
    bind_host = host or "0.0.0.0"
    target = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind_host,
                                                        bind_host)
    try:
        with socket.create_connection((target, number), timeout=0.3):
            return True
    except (OSError, ValueError):
        pass
    try:
        family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
        probe = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        return False
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((bind_host, number))
    except (OSError, ValueError):
        return True
    finally:
        probe.close()
    return False


def _connect(info: dict, timeout: float = 3.0) -> socket.socket:
    host = str(info.get("host") or DEFAULT_HOST)
    port = int(info.get("port") or DEFAULT_PORT)
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        raise ServiceError(f"service is not reachable at {host}:{port}: {exc}") from exc
    sock.settimeout(timeout)
    return sock


def _send_line(sock: socket.socket, message: dict) -> None:
    data = (json.dumps(message, separators=(",", ":")) + "\n").encode()
    sock.sendall(data)


def _hello(sock: socket.socket, info: dict, subscribe: bool = False) -> dict:
    # Speak the protocol the running daemon advertised, so a daemon from
    # before the rename keeps working until it is restarted.
    protocol = info.get("protocol")
    if protocol not in (PROTOCOL, *LEGACY_PROTOCOLS):
        protocol = PROTOCOL
    _send_line(sock, {
        "protocol": protocol,
        "version": VERSION,
        "token": str(info.get("token") or ""),
        "subscribe": bool(subscribe),
    })
    line = _read_line(sock, deadline=time.time() + 5.0)
    if line is None:
        raise ServiceError("service closed the connection during hello")
    try:
        reply = json.loads(line)
    except ValueError as exc:
        raise ServiceError(f"invalid service reply: {exc}") from exc
    if not reply.get("ok"):
        raise ServiceError(str(reply.get("error") or "service rejected the connection"))
    return reply


def _read_line(sock: socket.socket, deadline: float,
               buffer: bytearray | None = None) -> bytes | None:
    """Read one newline-delimited message, or ``None`` on timeout/close."""
    data = buffer if buffer is not None else bytearray()
    while True:
        index = data.find(b"\n")
        if index >= 0:
            line = bytes(data[:index])
            del data[:index + 1]
            return line
        remaining = deadline - time.time()
        if remaining <= 0:
            return None
        sock.settimeout(min(remaining, 1.0))
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            continue
        except OSError as exc:
            raise ServiceError(str(exc)) from exc
        if not chunk:
            return None
        data.extend(chunk)


def request(info: dict, op: str, timeout: float = 10.0, **params) -> dict:
    """Send one operation and return its response payload."""
    sock = _connect(info, timeout=min(timeout, 5.0))
    try:
        _hello(sock, info)
        request_id = secrets.token_hex(6)
        payload = {"id": request_id, "op": op}
        payload.update(params)
        _send_line(sock, payload)
        buffer = bytearray()
        deadline = time.time() + timeout
        while True:
            line = _read_line(sock, deadline, buffer)
            if line is None:
                raise ServiceError(f"service did not answer the {op} request")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("type") == "advert":
                continue
            if message.get("id") not in (None, request_id):
                continue
            if not message.get("ok"):
                raise ServiceError(str(message.get("error") or f"{op} failed"))
            return message
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _interpreter_ready() -> bool:
    """Whether this interpreter can run the service, including mesh bulbs."""
    if sys.version_info < (3, 12):
        return False
    required = ("bleak", "cryptography")
    if os.name != "nt":
        required += ("dbus", "gi")
    try:
        return all(importlib.util.find_spec(name) is not None
                   for name in required)
    except (ImportError, ValueError):
        return False


def _service_python() -> str:
    """Choose the interpreter for the background service.

    An explicit ``PLUGBEACON_SERVICE_PYTHON`` wins.  Otherwise prefer the
    interpreter already running the GUI when it can see the mesh and BlueZ
    packages; this lets distribution packages work without a virtual
    environment.  A project ``.venv`` is the fallback for systems where the
    optional packages were installed with pip.
    """
    override = paths.env("SERVICE_PYTHON")
    if override:
        return override
    if _interpreter_ready():
        return sys.executable
    root = package_root()
    if os.name == "nt":
        candidate = os.path.join(root, ".venv", "Scripts", "python.exe")
    else:
        candidate = os.path.join(root, ".venv", "bin", "python")
    return candidate if os.path.isfile(candidate) else sys.executable


def service_autostart_enabled() -> bool:
    """Whether the GUI should own the service lifecycle.

    ``PLUGBEACON_AUTO_SERVICE=0`` disables auto-start/stop.  On Linux a
    systemd unit for the service means an external supervisor owns it, so
    the GUI must not start a competing process or stop the supervised one
    when it exits.
    """
    setting = (paths.env("AUTO_SERVICE") or "").strip().lower()
    if setting in ("0", "no", "false", "off", "disabled"):
        return False
    if setting in ("1", "yes", "true", "on", "enabled"):
        return True
    if os.name == "nt":
        return True
    units = (
        os.path.expanduser("~/.config/systemd/user/plugbeacon.service"),
        "/etc/systemd/system/plugbeacon.service",
        "/lib/systemd/system/plugbeacon.service",
    )
    return not any(os.path.exists(path) for path in units)


# ------------------------------------------------------------- mesh helpers

def mesh_devices(info: dict, timeout: float = 20.0) -> dict:
    return request(info, "mesh_devices", timeout=timeout)


def mesh_status(info: dict, unicast: int, timeout: float = 60.0) -> dict:
    return request(info, "mesh_status", timeout=timeout, unicast=int(unicast))


def mesh_control(info: dict, unicast: int, action: str, value=None,
                 timeout: float = 75.0) -> dict:
    return request(info, "mesh_control", timeout=timeout,
                   unicast=int(unicast), action=action, value=value)


def mesh_release(info: dict, timeout: float = 15.0) -> dict:
    return request(info, "mesh_release", timeout=timeout)


def mesh_export(info: dict, path: str, *, kind: str = "mesh",
                unicast: int | None = None, timeout: float = 20.0) -> dict:
    params = {"path": path, "kind": kind}
    if unicast is not None:
        params["unicast"] = int(unicast)
    return request(info, "mesh_export", timeout=timeout, **params)


def mesh_import(info: dict, path: str, *, replace: bool = False,
                timeout: float = 30.0) -> dict:
    return request(info, "mesh_import", timeout=timeout, path=path,
                   replace=bool(replace))


def mesh_forget(info: dict, unicast: int, timeout: float = 15.0) -> dict:
    return request(info, "mesh_forget", timeout=timeout,
                   unicast=int(unicast))


def mesh_retries(info: dict, timeout: float = 15.0) -> dict:
    """List the pending scheduled retries for mesh bulbs."""
    return request(info, "mesh_retries", timeout=timeout)


def mesh_retry_cancel(info: dict, unicast: int | None = None,
                      timeout: float = 15.0) -> dict:
    """Cancel one pending retry, or every pending retry when omitted."""
    params = {}
    if unicast is not None:
        params["unicast"] = int(unicast)
    return request(info, "mesh_retry_cancel", timeout=timeout, **params)


def scheduled_retries(info: dict, timeout: float = 15.0) -> dict:
    """List pending scheduled retries for both plugs and mesh bulbs."""
    return request(info, "retries", timeout=timeout)


def retry_cancel(info: dict, kind: str | None = None, target=None,
                 timeout: float = 15.0) -> dict:
    """Cancel one pending retry, one device type, or the whole queue."""
    params = {}
    if kind is not None:
        params["kind"] = str(kind)
    if target is not None:
        params["target"] = str(target)
    return request(info, "retry_cancel", timeout=timeout, **params)


def mesh_rename(info: dict, unicast: int, name: str,
                timeout: float = 15.0) -> dict:
    return request(info, "mesh_rename", timeout=timeout,
                   unicast=int(unicast), name=str(name))


def mesh_set_controller(info: dict, address, timeout: float = 25.0) -> dict:
    """Change this computer's controller unicast address.

    ``address`` may be text such as ``"0x7fff"`` / ``"32767"`` or an int.
    """
    return request(info, "mesh_controller", timeout=timeout,
                   address=address)


def mesh_apply(info: dict, targets, action: str, value=None,
               timeout: float = 600.0) -> dict:
    """Apply one action to several bulbs (``targets`` may contain ``"*"``)."""
    return request(info, "mesh_apply", timeout=timeout,
                   targets=list(targets or ["*"]), action=action, value=value)


def mesh_scan(info: dict, seconds: float = 10.0) -> dict:
    """List unprovisioned bulbs and reachable mesh proxies."""
    seconds = max(3.0, min(30.0, float(seconds)))
    return request(info, "mesh_scan", timeout=seconds + 35.0,
                   seconds=seconds)


def mesh_provision(info: dict, name: str, uuid: str | None = None,
                   timeout: float = 320.0) -> dict:
    """Provision a factory-reset bulb; this can take a couple of minutes."""
    params = {"name": str(name or "Bulb")}
    if uuid:
        params["uuid"] = str(uuid)
    return request(info, "mesh_provision", timeout=timeout, **params)


# ------------------------------------------------------------------ manager

class ServiceManager:
    """Control a local ``plugbeacon.service`` daemon."""

    def __init__(self, info_path: str | None = None,
                 log_path: str | None = None,
                 python: str | None = None):
        self._explicit_info_path = info_path is not None
        self.info_path = info_path or service_info_path()
        self.log_path = log_path or service_log_path()
        self.python = python or _service_python()
        self._lock = threading.Lock()
        self._processes: dict[int, subprocess.Popen] = {}

    # -- info ------------------------------------------------------------
    def _candidates(self) -> list[tuple[dict, str]]:
        """Service infos that could describe a running daemon, best first.

        After the rename, a daemon started by the old version still has its
        ``service.json`` in ``~/.config/globeplug``.  Adopting it means the
        GUI can talk to it (and stop or restart it) instead of trying to bind
        the same port and failing.  A stale file from a crashed run can sit
        next to it, so callers that only need to display a path use
        :meth:`info` or :meth:`_live_info`.
        """
        files = [self.info_path]
        if not self._explicit_info_path:
            legacy = legacy_service_info_path()
            if legacy != self.info_path:
                files.append(legacy)
        found = []
        for path in files:
            info = read_service_info(path)
            if info is not None:
                found.append((info, path))
        return found

    def _live_info(self, timeout: float = 1.0) -> tuple[dict | None,
                                                        str | None]:
        for info, source in self._candidates():
            if self.ping(info, timeout=timeout)[0]:
                return info, source
        return None, None

    def info(self) -> dict | None:
        candidates = self._candidates()
        if len(candidates) <= 1:
            return candidates[0][0] if candidates else None
        # Both files exist (new and pre-rename): report the live daemon so
        # a stale file cannot hide it.  With one file this stays cheap.
        live, _source = self._live_info(timeout=0.5)
        return live if live is not None else candidates[0][0]

    def ping(self, info: dict | None = None, timeout: float = 1.5) -> tuple[bool, dict | str]:
        target = info if info is not None else self.info()
        if not target:
            return False, "the service is not running (no service.json)"
        try:
            reply = request(target, "ping", timeout=timeout)
        except ServiceError as exc:
            return False, str(exc)
        return True, reply

    def is_running(self, timeout: float = 1.5) -> bool:
        if self._live_info(timeout=timeout)[0] is not None:
            return True
        # A crash can leave service.json behind; keep a file only while the
        # advertised process still exists (POSIX check).
        for info, source in self._candidates():
            if not _pid_alive(info.get("pid")):
                clear_service_info(source, info.get("token"))
        return False

    def endpoint(self, info: dict | None = None) -> str:
        target = info if info is not None else self.info()
        if not target:
            return "not running"
        return f"{target.get('host') or DEFAULT_HOST}:{target.get('port')}"

    def status(self) -> dict:
        info, _source = self._live_info()
        if info is None:
            return {"running": False,
                    "error": "the service is not running"}
        try:
            reply = request(info, "status")
        except ServiceError as exc:
            return {"running": False, "error": str(exc), "info": info}
        result = dict(reply)
        result["running"] = True
        # Never echo the per-run token into status output or the GUI.
        result["info"] = {key: value for key, value in info.items()
                          if key != "token"}
        return result

    # -- lifecycle -------------------------------------------------------
    def _reap(self) -> None:
        """Collect service processes that have already exited."""
        for pid, process in list(self._processes.items()):
            if process.poll() is not None:
                try:
                    process.wait(timeout=0)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                self._processes.pop(pid, None)

    def start(self, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
              wait: float = 10.0, exit_with_pid: int | None = None) -> dict:
        with self._lock:
            self._reap()
            current = self._live_info(timeout=1.0)[0]
            if current is not None:
                return current

            if _port_in_use(host, port):
                raise ServiceError(
                    f"port {port} on {host} is already in use, but no "
                    "PlugBeacon service answered there.\n\n"
                    "A service from the old GlobePlug version or another "
                    "program is still running. Stop it and try again:\n"
                    "  Linux:    pkill -f globeplug.service\n"
                    "            (or: pkill -f plugbeacon.service)\n"
                    f"            (or: fuser -k {port}/tcp)\n"
                    "  Windows:  end the stray Python process in Task Manager"
                    "\n\n"
                    "Do not start the service with sudo: service.json is "
                    "per-user, so a root-owned service is invisible here.")

            token = secrets.token_hex(16)
            log_path = self.log_path
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            descriptor = os.open(log_path, os.O_WRONLY | os.O_CREAT
                                 | os.O_APPEND, 0o600)
            log_file = os.fdopen(descriptor, "ab", buffering=0)
            environment = os.environ.copy()
            root = package_root()
            existing = environment.get("PYTHONPATH")
            environment["PYTHONPATH"] = (root + (os.pathsep + existing)
                                          if existing else root)
            command = [self.python, "-m", "plugbeacon.service",
                       "--host", host, "--port", str(port),
                       "--token", token]
            if exit_with_pid:
                command += ["--exit-with-pid", str(int(exit_with_pid))]
            kwargs = {
                "stdin": subprocess.DEVNULL,
                "stdout": log_file,
                "stderr": subprocess.STDOUT,
                "cwd": root,
                "env": environment,
                "close_fds": True,
            }
            if os.name == "nt":
                flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                         | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                         | getattr(subprocess, "CREATE_NO_WINDOW", 0))
                kwargs["creationflags"] = flags
            else:
                kwargs["start_new_session"] = True
            try:
                process = subprocess.Popen(command, **kwargs)
            finally:
                log_file.close()
            self._processes[process.pid] = process

            deadline = time.time() + max(2.0, wait)
            last_error = "the service did not report ready"
            while time.time() < deadline:
                candidate = read_service_info(self.info_path)
                if candidate and candidate.get("token") == token:
                    ok, detail = self.ping(candidate, timeout=1.0)
                    if ok:
                        return candidate
                    last_error = str(detail)
                if process.poll() is not None:
                    last_error = (
                        f"the service exited with code {process.returncode}; "
                        f"see {log_path}")
                    break
                time.sleep(0.15)
            clear_service_info(self.info_path, token)
            tail = self.tail_log(12)
            if tail:
                last_error += "\n\n" + tail
            raise ServiceError(last_error)

    def stop(self, timeout: float = 8.0) -> bool:
        with self._lock:
            self._reap()
            candidates = self._candidates()
            info, source = self._live_info(timeout=1.0)
            if info is None:
                # Nothing answered: remove stale files so a later Start is
                # not misled.  The token check protects a newer run's file.
                for stale, path in candidates:
                    if not _pid_alive(stale.get("pid")):
                        clear_service_info(path, stale.get("token"))
                return bool(candidates)
            try:
                request(info, "shutdown", timeout=3.0)
            except ServiceError:
                pass
            deadline = time.time() + timeout
            while time.time() < deadline:
                if not self.ping(info, timeout=0.5)[0]:
                    break
                time.sleep(0.15)
            # The old daemon owns the legacy file and clears it itself; the
            # token check keeps a newer run's info safe either way.
            paths = {source, self.info_path}
            if not self._explicit_info_path:
                paths.add(legacy_service_info_path())
            for path in paths:
                clear_service_info(path, info.get("token"))
            # A stale file for a dead run must not shadow the next Start.
            for stale, path in candidates:
                if stale.get("token") == info.get("token"):
                    continue
                if not _pid_alive(stale.get("pid")):
                    clear_service_info(path, stale.get("token"))
            pid = int(info.get("pid") or 0)
            process = self._processes.pop(pid, None)
            if process is not None:
                try:
                    process.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    self._processes[pid] = process
            self._reap()
            return True

    def restart(self, host: str | None = None, port: int | None = None,
                wait: float = 10.0,
                exit_with_pid: int | None = None) -> dict:
        live, _source = self._live_info()
        current = live or self.info()
        if current is not None:
            host = host or current.get("host")
            port = port or current.get("port")
        self.stop()
        time.sleep(0.2)
        return self.start(host=host or DEFAULT_HOST,
                          port=int(port or DEFAULT_PORT), wait=wait,
                          exit_with_pid=exit_with_pid)

    def tail_log(self, lines: int = 80) -> str:
        try:
            with open(self.log_path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 64 * 1024))
                data = handle.read().decode("utf-8", "replace")
        except OSError:
            return ""
        rows = data.splitlines()
        return "\n".join(rows[-max(1, int(lines)):])


# ---------------------------------------------------------------- transport

class ServiceTransport:
    """GUI transport backed by a running PlugBeacon service."""

    name = "PlugBeacon service"
    can_send = True

    def __init__(self, manager: ServiceManager | None = None,
                 info: dict | None = None):
        self.manager = manager or ServiceManager()
        self._info = dict(info) if info else None
        self._scan_socket: socket.socket | None = None
        self._socket_lock = threading.Lock()
        self._last_error = ""

    # -- helpers ---------------------------------------------------------
    def _target(self) -> dict | None:
        if self._info:
            return self._info
        return self.manager.info()

    def refresh(self) -> bool:
        info = self.manager.info()
        if info is None:
            return False
        self._info = info
        return True

    def available(self) -> tuple[bool, str]:
        info = self._target()
        if info is None:
            return False, "the background service is not running"
        ok, detail = self.manager.ping(info)
        if not ok:
            return False, str(detail)
        self._info = info
        radio = detail.get("radio") if isinstance(detail, dict) else None
        message = (f"background service at {self.manager.endpoint(info)}"
                   + (f" ({radio})" if radio else ""))
        return True, message

    def switch(self, macs, value: int, repeats: int = 6,
               hold: float = 0.4) -> dict:
        info = self._target()
        if info is None:
            raise ServiceError("the background service is not running")
        targets = [("*" if mac == "*" else str(mac)) for mac in macs]
        if "*" in targets:
            timeout = 180.0
        else:
            timeout = max(
                15.0, 10.0 + repeats * max(1, len(targets)) * (hold + 0.1))
        return request(info, "switch", timeout=timeout, targets=targets,
                       value=int(value), repeats=int(repeats),
                       hold=float(hold))

    # -- transport interface ---------------------------------------------
    def scan(self, on_advert, stop: threading.Event) -> None:
        while not stop.is_set():
            info = self._target()
            if info is None:
                self._last_error = "the background service is not running"
                stop.wait(1.0)
                continue
            sock = None
            try:
                sock = _connect(info, timeout=3.0)
                _hello(sock, info, subscribe=True)
                sock.settimeout(None)
                with self._socket_lock:
                    self._scan_socket = sock
                buffer = bytearray()
                while not stop.is_set():
                    ready, _, _ = select.select([sock], [], [], 0.5)
                    if not ready:
                        continue
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buffer.extend(chunk)
                    while True:
                        index = buffer.find(b"\n")
                        if index < 0:
                            break
                        line = bytes(buffer[:index])
                        del buffer[:index + 1]
                        if not line:
                            continue
                        try:
                            message = json.loads(line)
                        except ValueError:
                            continue
                        if message.get("type") != "advert":
                            continue
                        advert = _decode_advert(message)
                        if advert is not None:
                            on_advert(advert)
            except (OSError, ValueError, ServiceError) as exc:
                self._last_error = str(exc)
                if not stop.is_set():
                    stop.wait(2.0)
            finally:
                with self._socket_lock:
                    if self._scan_socket is sock:
                        self._scan_socket = None
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    def send(self, frame: bytes, hold: float = 0.4) -> None:
        info = self._target()
        if info is None:
            raise ServiceError("the background service is not running")
        request(info, "send", timeout=max(5.0, hold + 5.0),
                frame=bytes(frame).hex(), hold=float(hold))

    def close(self) -> None:
        with self._socket_lock:
            sock = self._scan_socket
            self._scan_socket = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
