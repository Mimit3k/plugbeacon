"""TCP radio bridge for using the GUI on a computer without a radio.

Windows' own advertising API rejects AD types 0x07 and 0x09, which are the
two sections a Tuya Beacon frame is made of.  Windows can stand alone by
driving a dedicated WinUSB dongle (see :mod:`plugbeacon.hci_usb`), or it can
use this bridge: run it on a Linux machine with a Bluetooth adapter and point
the GUI at it:

    python3 -m plugbeacon.bridge --port 8765 --token secret
    # Windows:
    set PLUGBEACON_BRIDGE=radio-host:8765
    set PLUGBEACON_BRIDGE_TOKEN=secret

The line protocol is newline-delimited JSON.  The first message is a hello
(optionally carrying a shared token); the bridge then streams ``advert``
messages and accepts ``send`` requests.

Security: the default bind address is 127.0.0.1.  If you listen on a LAN, set
``--token`` (or use an SSH tunnel); the protocol itself is unencrypted.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import socket
import socketserver
import threading
import time

from plugbeacon import paths
from plugbeacon.transport import (
    Advert,
    LinuxTransport,
    TransportError,
    parse_manufacturer,
)

PROTOCOL = "plugbeacon-bridge"
#: Accepted while upgrading a bridge on one machine and a GUI on another.
LEGACY_PROTOCOLS = ("globeplug-bridge",)
VERSION = 1
DEFAULT_PORT = 8765
MAX_LINE = 64 * 1024


# ------------------------------------------------------------------- config

def config_path() -> str:
    return paths.config_path("radio.json")


def load_config() -> dict:
    try:
        with open(config_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_config(data: dict) -> None:
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                         0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(temporary, path)


def save_bridge_config(host: str, port: int, token: str) -> None:
    save_config({"mode": "bridge", "host": host, "port": int(port),
                 "token": token})


def save_local_config() -> None:
    save_config({"mode": "local"})


def save_winrt_config() -> None:
    save_config({"mode": "winrt"})


def save_hci_config(info) -> None:
    """Persist a raw-HCI USB dongle selection.

    ``info`` may be an :class:`HciDeviceInfo` or its ``to_config`` dict.
    """
    if hasattr(info, "to_config"):
        data = info.to_config()
    else:
        data = dict(info)
    data["mode"] = "hci"
    save_config(data)


def parse_endpoint(text: str) -> tuple[str, int]:
    text = text.strip()
    if not text:
        raise ValueError("empty bridge address")
    if text.startswith("["):  # [IPv6]:port
        host, _, rest = text[1:].partition("]")
        port = int(rest[1:]) if rest.startswith(":") else DEFAULT_PORT
        return host, port
    if text.count(":") == 1:
        host, port_text = text.rsplit(":", 1)
        return host, int(port_text)
    return text, DEFAULT_PORT


# ------------------------------------------------------------------- client

def _advert_message(advert: Advert) -> dict:
    return {
        "type": "advert",
        "mac": advert.mac,
        "status": advert.status,
        "payload": advert.payload.hex(),
        "rssi": advert.rssi,
    }


class BridgeTransport:
    """Scan and transmit through a ``plugbeacon.bridge`` server."""

    name = "Linux radio bridge"
    can_send = True

    def __init__(self, host: str, port: int = DEFAULT_PORT, token: str = "",
                 timeout: float = 5.0):
        self.host = host
        self.port = int(port)
        self.token = token or ""
        self.timeout = timeout
        self._send_lock = threading.Lock()
        self._send_socket: socket.socket | None = None
        self._send_buffer = bytearray()

    @property
    def endpoint(self) -> str:
        return f"{self.host}:{self.port}"

    @classmethod
    def from_env(cls) -> "BridgeTransport | None":
        spec = (paths.env("BRIDGE") or "").strip()
        if not spec:
            return None
        host, port = parse_endpoint(spec)
        return cls(host, port, paths.env("BRIDGE_TOKEN") or "")

    @classmethod
    def from_config(cls) -> "BridgeTransport | None":
        bridge = cls.from_env()
        if bridge is not None:
            return bridge
        config = load_config()
        if config.get("mode") != "bridge" or not config.get("host"):
            return None
        return cls(
            str(config["host"]),
            int(config.get("port") or DEFAULT_PORT),
            str(config.get("token") or ""),
        )

    @staticmethod
    def _read_line(sock: socket.socket, buffer: bytearray,
                   timeout: float) -> tuple[str, bytearray]:
        """Read one line without using a buffered file object.

        ``socket.makefile()`` objects become unusable after a timeout, which
        matters for the long-lived scan connection.
        """
        sock.settimeout(max(0.05, timeout))
        while b"\n" not in buffer:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("radio bridge closed the connection")
            buffer.extend(chunk)
        line, _, rest = bytes(buffer).partition(b"\n")
        return line.decode("utf-8", "replace"), bytearray(rest)

    def _open(self, scan: bool) -> tuple[socket.socket, bytearray, dict]:
        sock = socket.create_connection((self.host, self.port),
                                        timeout=self.timeout)
        hello = {
            "op": "hello",
            "protocol": PROTOCOL,
            "version": VERSION,
            "token": self.token,
            "scan": scan,
        }
        sock.sendall((json.dumps(hello) + "\n").encode("utf-8"))
        try:
            line, buffer = self._read_line(sock, bytearray(), self.timeout)
            reply = json.loads(line)
        except (OSError, ValueError) as exc:
            sock.close()
            raise TransportError(f"bad reply from radio bridge: {exc}") from exc
        if reply.get("type") != "hello":
            sock.close()
            raise TransportError(
                reply.get("error") or "radio bridge rejected the connection")
        return sock, buffer, reply

    def available(self) -> tuple[bool, str]:
        try:
            sock, _buffer, reply = self._open(scan=False)
        except (OSError, ValueError, TransportError) as exc:
            return False, f"radio bridge {self.endpoint} unavailable: {exc}"
        sock.close()
        detail = reply.get("transport") or "Linux"
        return True, f"{detail} via radio bridge at {self.endpoint}"

    def scan(self, on_advert, stop: threading.Event) -> None:
        sock, buffer, _reply = self._open(scan=True)
        try:
            while not stop.is_set():
                try:
                    line, buffer = self._read_line(sock, buffer, 1.0)
                except (socket.timeout, TimeoutError):
                    continue
                except (OSError, ConnectionError) as exc:
                    if stop.is_set():
                        break
                    raise TransportError(
                        f"radio bridge connection lost: {exc}") from exc
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message.get("type") == "error":
                    raise TransportError(
                        message.get("error") or "radio bridge error")
                if message.get("type") != "advert":
                    continue
                try:
                    payload = bytes.fromhex(str(message["payload"]))
                except (KeyError, TypeError, ValueError):
                    continue
                advert = parse_manufacturer(
                    payload,
                    address=str(message.get("mac") or ""),
                    rssi=int(message.get("rssi") or 0),
                )
                if advert is not None:
                    on_advert(advert)
        finally:
            sock.close()

    def _close_send(self) -> None:
        if self._send_socket is not None:
            try:
                self._send_socket.close()
            except OSError:
                pass
        self._send_socket = None
        self._send_buffer = bytearray()

    def _ensure_send(self) -> None:
        if self._send_socket is None:
            self._send_socket, self._send_buffer, _reply = self._open(
                scan=False)

    def send(self, frame: bytes, hold: float = 0.4) -> None:
        if len(frame) != 31:
            raise ValueError("frame must be 31 bytes")
        request = json.dumps({
            "op": "send",
            "frame": frame.hex(),
            "hold": max(0.05, min(float(hold), 10.0)),
        }) + "\n"
        with self._send_lock:
            last_error: Exception | None = None
            for attempt in range(2):
                try:
                    self._ensure_send()
                    self._send_socket.sendall(request.encode("utf-8"))
                    deadline = time.time() + 15.0
                    while time.time() < deadline:
                        line, self._send_buffer = self._read_line(
                            self._send_socket, self._send_buffer,
                            max(0.2, deadline - time.time()))
                        message = json.loads(line)
                        if message.get("type") == "sent":
                            return
                        if message.get("type") == "error":
                            raise TransportError(
                                message.get("error") or "send failed")
                        # Ignore anything else (hello, stray adverts).
                    raise TransportError("radio bridge did not acknowledge")
                except TransportError:
                    self._close_send()
                    raise
                except (OSError, ValueError, ConnectionError) as exc:
                    last_error = exc
                    self._close_send()
            raise TransportError(f"radio bridge send failed: {last_error}")

    def close(self) -> None:
        with self._send_lock:
            self._close_send()


# ------------------------------------------------------------------- server

def _authenticate(expected: str, supplied: str) -> bool:
    if not expected:
        return True
    return hmac.compare_digest(str(expected), str(supplied))


class _Hub:
    def __init__(self, transport: LinuxTransport):
        self.transport = transport
        self.clients: set = set()
        self.latest: dict[str, Advert] = {}
        self.lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="bridge-scan",
                                       daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        while not self.stop.is_set():
            try:
                self.transport.scan(self._on_advert, self.stop)
            except Exception as exc:
                print(f"bridge: scan error: {exc}", flush=True)
                self.stop.wait(2.0)

    def _on_advert(self, advert: Advert) -> None:
        message = _advert_message(advert)
        with self.lock:
            self.latest[advert.mac] = advert
            clients = list(self.clients)
        for client in clients:
            if not client.send_json(message):
                self.remove(client)

    def add(self, client) -> None:
        with self.lock:
            self.clients.add(client)
            latest = list(self.latest.values())
        for advert in latest:
            client.send_json(_advert_message(advert))

    def remove(self, client) -> None:
        with self.lock:
            self.clients.discard(client)

    def send(self, frame: bytes, hold: float) -> None:
        with self.send_lock:
            self.transport.send(frame, hold=hold)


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
                # ValueError covers writes to an already-closed socket file.
                return False

    def handle(self) -> None:
        try:
            line = self.rfile.readline(MAX_LINE)
            if not line:
                return
            hello = json.loads(line)
            if hello.get("protocol") not in (PROTOCOL, *LEGACY_PROTOCOLS):
                self.send_json({"type": "error",
                                "error": "not a PlugBeacon bridge client"})
                return
            if not _authenticate(self.server.token, hello.get("token", "")):
                self.send_json({"type": "error", "error": "invalid bridge token"})
                return
            self.send_json({
                "type": "hello",
                "protocol": PROTOCOL,
                "version": VERSION,
                "transport": self.server.hub.transport.name,
            })
            if hello.get("scan", True):
                self.server.hub.add(self)
                self._subscribed = True

            for line in self.rfile:
                if len(line) > MAX_LINE:
                    self.send_json({"type": "error", "error": "request too big"})
                    continue
                try:
                    request = json.loads(line)
                except ValueError:
                    self.send_json({"type": "error", "error": "invalid JSON"})
                    continue
                operation = request.get("op")
                if operation == "ping":
                    self.send_json({"type": "pong"})
                elif operation == "send":
                    try:
                        frame = bytes.fromhex(str(request.get("frame", "")))
                        if len(frame) != 31:
                            raise ValueError("frame must be 31 bytes")
                        hold = float(request.get("hold", 0.4))
                        self.server.hub.send(frame, hold)
                    except Exception as exc:
                        self.send_json({"type": "error", "error": str(exc)})
                    else:
                        self.send_json({"type": "sent", "ok": True})
                elif operation == "close":
                    break
                else:
                    self.send_json({"type": "error",
                                    "error": f"unknown operation {operation!r}"})
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        finally:
            if self._subscribed:
                self.server.hub.remove(self)


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, handler, hub: _Hub, token: str):
        super().__init__(address, handler)
        self.hub = hub
        self.token = token


def serve(host: str = "127.0.0.1", port: int = DEFAULT_PORT,
          token: str = "", adapter: str = "hci0") -> None:
    transport = LinuxTransport(adapter)
    ok, message = transport.available()
    if not ok:
        raise SystemExit(f"radio bridge cannot start: {message}")
    hub = _Hub(transport)
    hub.start()
    if host not in ("127.0.0.1", "::1", "localhost") and not token:
        print("warning: listening on a LAN address without --token; anyone "
              "on the network can control your plugs.", flush=True)
    server = _Server((host, port), _Handler, hub, token)
    print(f"PlugBeacon radio bridge on {host}:{port} "
          f"({message}{', token required' if token else ''})", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        hub.stop.set()
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Expose the local Linux Bluetooth radio to the PlugBeacon GUI")
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"TCP port (default {DEFAULT_PORT})")
    parser.add_argument("--token", default=paths.env("BRIDGE_TOKEN") or "",
                        help="shared token required from clients")
    parser.add_argument("--adapter", default="hci0",
                        help="Bluetooth adapter (default hci0)")
    args = parser.parse_args()
    serve(args.host, args.port, args.token, args.adapter)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
