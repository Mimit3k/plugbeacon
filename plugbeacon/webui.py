"""Optional LAN web interface for the PlugBeacon service.

The web server runs inside the background service, in the same process that
owns the radio.  It therefore reuses the service's device registries, the
shared ``send_lock``, the schedule file, and the pending-retry queues; the
page is only a different front end to the same operations.

The listener is disabled unless ``web.json`` enables it.  It can require a
password (stored only as a scrypt hash) or run open on a trusted LAN when no
hash is configured.  ``web.json`` lives next to ``devices.json`` and is mode
``0600`` on Linux.  The existing JSON control socket stays on loopback; this is a separate
HTTP listener on a separate port.

This module uses only the standard library, so enabling the web interface does
not change the Linux or Windows dependency set.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from plugbeacon import paths
from plugbeacon.devices import format_mac, normalize_mac
from plugbeacon.schedules import (
    Schedule,
    ScheduleStore,
    describe_targets,
    format_days,
    local_zone,
    parse_unicast,
)
from plugbeacon.service_client import VERSION

FORMAT = "plugbeacon-web"
CONFIG_VERSION = 1
DEFAULT_PORT = 8780
DEFAULT_BIND = "0.0.0.0"
SESSION_SECONDS = 30 * 24 * 60 * 60
COOKIE_NAME = "pb_web"
MAX_BODY = 64 * 1024
LOGIN_WINDOW = 300.0
LOGIN_LIMIT = 8

_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_COLOUR = re.compile(r"#[0-9a-fA-F]{6}\Z")
_BULB_STATUS = re.compile(r"^/api/bulbs/([^/]+)/status$")
_SCHEDULE = re.compile(r"^/api/schedules/([0-9a-zA-Z]+)(/enabled)?$")

_WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
_ASSETS = ("index.html", "login.html", "app.css", "app.js", "login.js")
_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}


# ----------------------------------------------------------------- config

def default_web_path() -> str:
    override = paths.env("WEB")
    if override:
        return override
    return paths.config_path("web.json")


def _defaults() -> dict:
    return {
        "format": FORMAT,
        "version": CONFIG_VERSION,
        "enabled": False,
        "bind": DEFAULT_BIND,
        "port": DEFAULT_PORT,
        "password_hash": "",
        "secret": "",
        "saved_at": 0.0,
    }


def load_config(path: str | None = None) -> dict:
    """Read ``web.json``, falling back to safe defaults."""
    path = path or default_web_path()
    config = _defaults()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError):
        return config
    if not isinstance(data, dict):
        return config
    config["enabled"] = bool(data.get("enabled"))
    try:
        port = int(data.get("port") or DEFAULT_PORT)
    except (TypeError, ValueError):
        port = DEFAULT_PORT
    config["port"] = port if 1 <= port <= 65535 else DEFAULT_PORT
    bind = str(data.get("bind") or DEFAULT_BIND).strip()
    try:
        ipaddress.ip_address(bind)
    except ValueError:
        bind = DEFAULT_BIND
    config["bind"] = bind
    config["password_hash"] = str(data.get("password_hash") or "")
    config["secret"] = str(data.get("secret") or "")
    try:
        config["saved_at"] = float(data.get("saved_at") or 0.0)
    except (TypeError, ValueError):
        config["saved_at"] = 0.0
    return config


def save_config(config: dict, path: str | None = None) -> dict:
    """Validate and atomically store the web configuration."""
    path = path or default_web_path()
    payload = _defaults()
    payload.update({
        "enabled": bool(config.get("enabled")),
        "port": int(config.get("port") or DEFAULT_PORT),
        "bind": str(config.get("bind") or DEFAULT_BIND),
        "password_hash": str(config.get("password_hash") or ""),
        "secret": str(config.get("secret") or ""),
        "saved_at": time.time(),
    })
    if not 1 <= payload["port"] <= 65535:
        raise ValueError("web port must be between 1 and 65535")
    try:
        ipaddress.ip_address(payload["bind"])
    except ValueError as exc:
        raise ValueError("web bind address must be an IP address") from exc
    if not payload["secret"] and payload["password_hash"]:
        payload["secret"] = secrets.token_hex(32)
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temporary = path + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                         0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return payload


# --------------------------------------------------------------- password

def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R,
        p=_SCRYPT_P, dklen=32)
    return (f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}$"
            f"{salt.hex()}${digest.hex()}")


def verify_password(stored: str, password: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = str(stored).split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.scrypt(
            str(password).encode("utf-8"), salt=salt, n=int(n), r=int(r),
            p=int(p), dklen=len(expected))
    except (TypeError, ValueError):
        return False
    return len(expected) > 0 and hmac.compare_digest(expected, actual)


def set_password(config: dict, password: str) -> dict:
    """Store a new password, or clear it to allow open access.

    Any non-empty password is accepted.  An empty password removes the
    stored hash and the session secret, which also invalidates existing
    sessions.
    """
    password = str(password)
    if password:
        config["password_hash"] = hash_password(password)
        config["secret"] = ""
    else:
        config["password_hash"] = ""
        config["secret"] = ""
    return config


# ---------------------------------------------------------------- session

def issue_session(secret: str, now: float | None = None) -> str:
    expiry = int(now if now is not None else time.time()) + SESSION_SECONDS
    signature = hmac.new(str(secret).encode("utf-8"), str(expiry).encode(),
                         hashlib.sha256).hexdigest()
    return f"{expiry}.{signature}"


def check_session(secret: str, token: str,
                  now: float | None = None) -> bool:
    if not secret or not token:
        return False
    try:
        expiry_text, signature = str(token).split(".", 1)
        expiry = int(expiry_text)
    except (TypeError, ValueError):
        return False
    if expiry < int(now if now is not None else time.time()):
        return False
    expected = hmac.new(str(secret).encode("utf-8"), expiry_text.encode(),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


# ------------------------------------------------------------- networking

def local_addresses() -> list[str]:
    """Best-effort IPv4 addresses of this machine, primary first."""
    found: list[str] = []
    try:
        # A UDP connect only asks the OS to choose a route/source address;
        # it sends no packet and does not contact the network.
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("8.8.8.8", 80))
            address = probe.getsockname()[0]
        finally:
            probe.close()
        if address and not address.startswith("127."):
            found.append(address)
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            address = info[4][0]
            if address.startswith("127.") or address in found:
                continue
            found.append(address)
    except OSError:
        pass
    return found


def describe_urls(config: dict, port: int | None = None) -> list[str]:
    port = int(port if port is not None else config.get("port") or
               DEFAULT_PORT)
    bind = str(config.get("bind") or DEFAULT_BIND)
    if bind not in ("0.0.0.0", "::"):
        hosts = [bind]
    else:
        hosts = local_addresses()
    urls = []
    for host in hosts:
        if ":" in host:
            host = f"[{host}]"
        urls.append(f"http://{host}:{port}")
    return urls


# ----------------------------------------------------------------- assets

def _load_assets(directory: str | None = None) -> dict[str, tuple[bytes, str]]:
    directory = directory or _WEB_DIR
    assets: dict[str, tuple[bytes, str]] = {}
    for name in _ASSETS:
        path = os.path.join(directory, name)
        try:
            with open(path, "rb") as handle:
                body = handle.read()
        except OSError:
            continue
        extension = os.path.splitext(name)[1].lower()
        assets[name] = (body, _TYPES.get(extension,
                                         "application/octet-stream"))
    return assets


# ------------------------------------------------------------ state views

def _log(web: "WebServer", message: str) -> None:
    logger = getattr(web.hub, "log", None)
    if callable(logger):
        try:
            logger(message)
        except Exception:
            pass


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _plug_state(web: "WebServer") -> list[dict]:
    hub = web.hub
    last = getattr(hub, "last_sent", None) or {}
    macs = [str(mac) for mac in last.get("macs") or []]
    when = _safe_float(last.get("time"))
    value = last.get("value")
    if macs and value in (0, 1):
        with web.lock:
            for mac in macs:
                current = web.plug_last.get(mac)
                if current is None or when >= current.get("time", 0.0):
                    web.plug_last[mac] = {"value": int(value), "time": when}
    try:
        store = hub.fresh_store()
        devices = list(store.devices.values())
    except Exception:
        devices = []
    items = []
    for device in devices:
        mac = str(device.mac)
        with web.lock:
            cached = web.plug_last.get(mac)
        items.append({
            "id": f"plug:{mac}",
            "mac": format_mac(mac),
            "name": device.name or format_mac(mac),
            "on": (None if cached is None else int(cached["value"])),
            "last": dict(cached) if cached else None,
        })
    items.sort(key=lambda item: item["name"].lower())
    return items


def _bulb_state(web: "WebServer") -> tuple[list[dict], str]:
    hub = web.hub
    info = {}
    try:
        info = hub.mesh_info()
    except Exception:
        info = {}
    if not int(info.get("bulbs") or 0):
        return [], ""
    try:
        devices = hub.mesh().devices()
    except Exception as exc:
        return [], str(exc) or type(exc).__name__
    items = []
    with web.lock:
        for device in devices:
            try:
                unicast = int(device["unicast"])
            except (KeyError, TypeError, ValueError):
                continue
            cached = dict(web.bulb_state.get(unicast) or {})
            level = cached.get("level_pct", device.get("last_level_pct"))
            items.append({
                "id": f"bulb:0x{unicast:04x}",
                "unicast": unicast,
                "address": f"0x{unicast:04x}",
                "name": device.get("name") or f"0x{unicast:04x}",
                "has_colour": bool(device.get("has_colour")),
                "has_temperature": bool(device.get("has_temperature")),
                "on": cached.get("on"),
                "level_pct": level,
                "temperature": cached.get("temperature",
                                          device.get("temperature")),
                "hue": cached.get("hue", device.get("hue")),
                "saturation": cached.get("saturation",
                                         device.get("saturation")),
                "mode": cached.get("mode", device.get("mode")),
                "temperature_range": cached.get("temperature_range"),
                "reachable": cached.get("reachable"),
            })
    items.sort(key=lambda item: item["unicast"])
    return items, ""


def _retry_state(web: "WebServer") -> dict:
    try:
        reply = web.hub.scheduled_retries()
    except Exception:
        return {"count": 0, "items": []}
    items = []
    for entry in reply.get("retries") or []:
        items.append({
            "kind": entry.get("kind"),
            "name": entry.get("name") or entry.get("target") or "",
            "target": entry.get("target") or "",
            "action": entry.get("action") or "",
            "action_text": entry.get("action_text") or "",
            "value": entry.get("value"),
            "due_in": _safe_float(entry.get("due_in")),
            "next_at": entry.get("next_at") or "",
            "attempts": int(entry.get("attempts") or 0),
            "error": entry.get("error") or "",
            "source": entry.get("source") or "",
        })
    return {"count": len(items), "items": items}


def _schedule_state(web: "WebServer") -> list[dict]:
    store = getattr(web.hub, "schedule_store", None)
    path = getattr(store, "path", None)
    if not path:
        return []
    try:
        schedules = ScheduleStore(path).all()
    except Exception:
        return []
    now = datetime.now(local_zone())
    items = []
    for schedule in schedules:
        item = schedule.to_json()
        item["days_text"] = format_days(schedule.days)
        item["targets_text"] = describe_targets(schedule.targets)
        item["action_text"] = schedule.describe_action()
        candidate = schedule.next_after(now)
        item["next"] = candidate.isoformat() if candidate else None
        items.append(item)
    items.sort(key=lambda item: (str(item.get("time") or ""),
                                 str(item.get("name") or "").lower()))
    return items


def build_state(web: "WebServer") -> dict:
    hub = web.hub
    transport = getattr(hub, "transport", None)
    bulbs, bulb_error = _bulb_state(web)
    mesh = {}
    try:
        mesh = hub.mesh_info()
    except Exception:
        mesh = {}
    return {
        "now": time.time(),
        "version": VERSION,
        "auth": bool(web.config.get("password_hash")),
        "service": {
            "radio": getattr(transport, "name", "unknown"),
            "can_send": bool(getattr(transport, "can_send", True)),
            "radio_ok": bool(getattr(hub, "radio_ok", True)),
            "radio_message": str(getattr(hub, "radio_message", "") or ""),
            "uptime": max(0.0, time.time() - _safe_float(
                getattr(hub, "started", time.time()))),
            "mesh": {
                "bulbs": int(mesh.get("bulbs") or 0),
                "connected": bool(mesh.get("connected")),
                "error": str(mesh.get("error") or ""),
            },
        },
        "plugs": _plug_state(web),
        "bulbs": bulbs,
        "bulb_error": bulb_error,
        "retries": _retry_state(web),
        "schedules": _schedule_state(web),
    }


# ---------------------------------------------------------------- handler

class _HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PlugBeacon"
    sys_version = ""

    @property
    def web(self) -> "WebServer":
        return self.server.web

    def log_message(self, _format: str, *args) -> None:
        # Polling every few seconds would drown the service log.
        pass

    # -- helpers ------------------------------------------------------
    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'")

    def _send_bytes(self, status: int, content_type: str, body: bytes,
                    cookies: list[str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        for cookie in cookies or []:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (OSError, ValueError):
            pass

    def _json(self, payload: dict, status: int = 200,
              cookies: list[str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body,
                         cookies)

    def _asset(self, name: str, status: int = 200) -> bool:
        item = self.web.assets.get(name)
        if item is None:
            return False
        body, content_type = item
        self._send_bytes(status, content_type, body)
        return True

    def _cookie_token(self) -> str:
        raw = self.headers.get("Cookie")
        if not raw:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return ""
        morsel = jar.get(COOKIE_NAME)
        return morsel.value if morsel is not None else ""

    def _authed(self) -> bool:
        if not self.web.config.get("password_hash"):
            # No password configured means the page is intentionally open.
            return True
        return check_session(self.web.config.get("secret", ""),
                             self._cookie_token())

    def _require_auth(self) -> None:
        if not self._authed():
            raise _HttpError(401, "sign in first")

    def _require_same_origin(self) -> None:
        if self.headers.get("X-Requested-With") != "PlugBeacon":
            raise _HttpError(403, "missing PlugBeacon request header")

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            raise _HttpError(400, "invalid Content-Length")
        if length < 0:
            raise _HttpError(400, "invalid Content-Length")
        if length > MAX_BODY:
            raise _HttpError(413, "request body is too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            raise _HttpError(400, "invalid JSON")
        if not isinstance(data, dict):
            raise _HttpError(400, "expected a JSON object")
        return data

    def _route(self) -> tuple[str, str]:
        parts = urlsplit(self.path)
        return parts.path, parts.query

    # -- HTTP ---------------------------------------------------------
    def do_GET(self) -> None:
        self._run(self._get)

    def do_POST(self) -> None:
        self._run(self._post)

    def do_DELETE(self) -> None:
        self._run(self._delete)

    def do_HEAD(self) -> None:
        self._json({"error": "method not allowed"}, 405)

    def do_PUT(self) -> None:
        self._json({"error": "method not allowed"}, 405)

    def _run(self, action) -> None:
        try:
            action()
        except _HttpError as exc:
            self._json({"error": exc.message}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            _log(self.web, f"web request failed: {exc}")
            self._json({"error": str(exc) or "request failed"}, 500)

    def _get(self) -> None:
        path, _query = self._route()
        if path in ("/", "/index.html", "/login"):
            if self._authed():
                if path == "/login":
                    self._redirect("/")
                    return
                if self._asset("index.html"):
                    return
            elif self._asset("login.html"):
                return
            raise _HttpError(404, "page not found")
        if path == "/app.css":
            if not self._asset("app.css"):
                raise _HttpError(404, "not found")
            return
        if path == "/app.js":
            if not self._asset("app.js"):
                raise _HttpError(404, "not found")
            return
        if path == "/login.js":
            if not self._asset("login.js"):
                raise _HttpError(404, "not found")
            return
        if path == "/favicon.ico":
            self._send_bytes(204, "image/x-icon", b"")
            return
        if path == "/api/state":
            self._require_auth()
            self._json(build_state(self.web))
            return
        match = _BULB_STATUS.match(path)
        if match:
            self._require_auth()
            # Reading a bulb opens the GATT link, so keep it behind the same
            # custom-header check as the mutating endpoints.
            self._require_same_origin()
            self._json(self._bulb_status(match.group(1)))
            return
        raise _HttpError(404, "not found")

    def _post(self) -> None:
        path, _query = self._route()
        if path == "/api/login":
            self._login()
            return
        if path == "/api/logout":
            self._logout()
            return
        self._require_auth()
        self._require_same_origin()
        data = self._body()
        if path == "/api/plugs/switch":
            self._json(self._plug_switch(data))
            return
        if path == "/api/bulbs/control":
            self._json(self._bulb_control(data))
            return
        if path == "/api/retries/cancel":
            self._json(self._retry_cancel(data))
            return
        if path == "/api/schedules":
            self._json(self._schedule_save(data))
            return
        match = _SCHEDULE.match(path)
        if match and match.group(2) == "/enabled":
            self._json(self._schedule_enable(match.group(1), data))
            return
        raise _HttpError(404, "not found")

    def _delete(self) -> None:
        path, _query = self._route()
        self._require_auth()
        self._require_same_origin()
        match = _SCHEDULE.match(path)
        if match and match.group(2) is None:
            self._json(self._schedule_delete(match.group(1)))
            return
        raise _HttpError(404, "not found")

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.end_headers()

    # -- auth ---------------------------------------------------------
    def _login(self) -> None:
        self._require_same_origin()
        client = self.client_address[0]
        if self.web.limiter.blocked(client):
            raise _HttpError(429, "too many failed attempts; wait a few "
                                  "minutes")
        data = self._body()
        password = str(data.get("password") or "")
        config = self.web.config
        if not config.get("password_hash"):
            raise _HttpError(400, "no password is set; the page is open")
        if not verify_password(config["password_hash"], password):
            self.web.limiter.fail(client)
            raise _HttpError(401, "wrong password")
        self.web.limiter.clear(client)
        token = issue_session(config.get("secret", ""))
        cookie = (f"{COOKIE_NAME}={token}; Path=/; Max-Age={SESSION_SECONDS}; "
                  f"HttpOnly; SameSite=Strict")
        self._json({"ok": True}, cookies=[cookie])

    def _logout(self) -> None:
        self._require_same_origin()
        cookie = f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
        self._json({"ok": True}, cookies=[cookie])

    # -- device control ----------------------------------------------
    def _plug_switch(self, data: dict) -> dict:
        value = data.get("value")
        if value not in (0, 1, True, False):
            raise _HttpError(400, "value must be 0 or 1")
        value = 1 if value in (1, True) else 0
        if data.get("all"):
            targets = ["*"]
        else:
            raw = data.get("macs")
            if raw is None or raw == []:
                raise _HttpError(400, "choose at least one plug")
            if not isinstance(raw, list):
                raw = [raw]
            targets = []
            for item in raw:
                try:
                    targets.append(normalize_mac(str(item)))
                except ValueError as exc:
                    raise _HttpError(400, str(exc))
        try:
            result = self.web.hub.switch(targets, value, source="web")
        except Exception as exc:
            raise _HttpError(400, str(exc) or "the plug command failed")
        macs = [str(mac) for mac in result.get("macs") or []]
        now = time.time()
        with self.web.lock:
            for mac in macs:
                self.web.plug_last[mac] = {"value": value, "time": now}
        return {"ok": True, "result": result}

    def _parse_bulb(self, value) -> int:
        try:
            return parse_unicast(value)
        except ValueError as exc:
            raise _HttpError(400, str(exc))

    def _bulb_control(self, data: dict) -> dict:
        unicast = self._parse_bulb(data.get("unicast"))
        action = str(data.get("action") or "")
        value = data.get("value")
        if action == "power":
            if value in (True, 1):
                value = True
            elif value in (False, 0):
                value = False
            else:
                raise _HttpError(400, "power must be true or false")
        elif action == "level":
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise _HttpError(400, "brightness must be 0..100")
            if not 0 <= value <= 100:
                raise _HttpError(400, "brightness must be 0..100")
        elif action == "temperature":
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise _HttpError(400, "temperature must be 1000..10000 K")
            if not 1000 <= value <= 10000:
                raise _HttpError(400, "temperature must be 1000..10000 K")
        elif action == "colour":
            value = str(value or "").strip()
            if not _COLOUR.match(value):
                raise _HttpError(400, "colour must be #rrggbb")
        elif action == "hue_sat":
            if (not isinstance(value, (list, tuple)) or len(value) != 2):
                raise _HttpError(400, "hue_sat needs [hue, saturation]")
            try:
                hue, saturation = int(value[0]), int(value[1])
            except (TypeError, ValueError):
                raise _HttpError(400, "hue_sat values must be numbers")
            if not (0 <= hue <= 360 and 0 <= saturation <= 100):
                raise _HttpError(400, "hue must be 0..360 and saturation "
                                      "0..100")
            value = [hue, saturation]
        else:
            raise _HttpError(400, "unknown bulb action")
        try:
            with self.web.hub.send_lock:
                status = self.web.hub.mesh().control(unicast, action, value)
        except Exception as exc:
            raise _HttpError(400, str(exc) or "the bulb command failed")
        self._remember_bulb(unicast, status)
        self.web.touch_mesh()
        return {"ok": True, "status": status}

    def _bulb_status(self, value) -> dict:
        unicast = self._parse_bulb(value)
        try:
            with self.web.hub.send_lock:
                status = self.web.hub.mesh().status(unicast)
        except Exception as exc:
            raise _HttpError(400, str(exc) or "could not read the bulb")
        self._remember_bulb(unicast, status)
        self.web.touch_mesh()
        return {"ok": True, "status": status}

    def _remember_bulb(self, unicast: int, status: dict) -> None:
        if not isinstance(status, dict):
            return
        update = {}
        for name in ("on", "level_pct", "temperature", "hue", "saturation",
                     "mode"):
            if name in status:
                update[name] = status[name]
        span = status.get("temperature_range")
        if isinstance(span, (list, tuple)) and len(span) == 2:
            try:
                low, high = int(span[0]), int(span[1])
            except (TypeError, ValueError):
                pass
            else:
                if 1000 <= low < high <= 10000:
                    update["temperature_range"] = [low, high]
        update["reachable"] = True
        with self.web.lock:
            self.web.bulb_state.setdefault(int(unicast), {}).update(update)

    # -- retries ------------------------------------------------------
    def _retry_cancel(self, data: dict) -> dict:
        kind = data.get("kind")
        target = data.get("target")
        if kind not in (None, "mesh", "plug"):
            raise _HttpError(400, "kind must be mesh or plug")
        try:
            reply = self.web.hub.retry_cancel(kind, target)
        except Exception as exc:
            raise _HttpError(400, str(exc) or "could not cancel the retry")
        reply.pop("retries", None)
        reply.update(_retry_state(self.web))
        return reply

    # -- schedules ----------------------------------------------------
    def _schedule_save(self, data: dict) -> dict:
        schedule_id = str(data.get("id") or "").strip()
        payload = dict(data)
        payload["id"] = schedule_id or None
        try:
            with self.web.schedule_lock:
                path = self.web.schedule_path()
                store = ScheduleStore(path)
                if schedule_id and store.get(schedule_id) is None:
                    raise _HttpError(404, "that schedule no longer exists")
                kind = str(payload.get("kind") or "plug")
                targets = payload.get("targets")
                if targets is not None and not isinstance(targets, list):
                    raise _HttpError(400, "targets must be a list")
                if kind == "plug" and isinstance(targets, list) and \
                        "*" not in targets:
                    normalized = []
                    for target in targets:
                        normalized.append(normalize_mac(str(target)))
                    payload["targets"] = normalized
                if payload.get("id") is None:
                    payload.pop("id", None)
                schedule = Schedule.from_json(payload)
                store.upsert(schedule)
        except _HttpError:
            raise
        except (TypeError, ValueError, KeyError) as exc:
            raise _HttpError(400, str(exc) or "invalid schedule")
        except OSError as exc:
            raise _HttpError(500, f"could not save schedules: {exc}")
        return {"ok": True, "schedules": _schedule_state(self.web)}

    def _schedule_enable(self, schedule_id: str, data: dict) -> dict:
        enabled = bool(data.get("enabled"))
        try:
            with self.web.schedule_lock:
                store = ScheduleStore(self.web.schedule_path())
                if not store.set_enabled(schedule_id, enabled):
                    raise _HttpError(404, "that schedule no longer exists")
        except _HttpError:
            raise
        except OSError as exc:
            raise _HttpError(500, f"could not save schedules: {exc}")
        return {"ok": True, "schedules": _schedule_state(self.web)}

    def _schedule_delete(self, schedule_id: str) -> dict:
        try:
            with self.web.schedule_lock:
                store = ScheduleStore(self.web.schedule_path())
                if not store.remove(schedule_id):
                    raise _HttpError(404, "that schedule no longer exists")
        except _HttpError:
            raise
        except OSError as exc:
            raise _HttpError(500, f"could not save schedules: {exc}")
        return {"ok": True, "schedules": _schedule_state(self.web)}


# ------------------------------------------------------------------ server

class _Limiter:
    """Small in-memory failed-login limiter, per client address."""

    def __init__(self, limit: int = LOGIN_LIMIT,
                 window: float = LOGIN_WINDOW):
        self.limit = int(limit)
        self.window = float(window)
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def _prune(self, now: float) -> None:
        for key, stamps in list(self._failures.items()):
            kept = [stamp for stamp in stamps if now - stamp < self.window]
            if kept:
                self._failures[key] = kept
            else:
                del self._failures[key]

    def blocked(self, client: str) -> bool:
        with self._lock:
            now = time.time()
            self._prune(now)
            return len(self._failures.get(client, ())) >= self.limit

    def fail(self, client: str) -> None:
        with self._lock:
            now = time.time()
            self._prune(now)
            self._failures.setdefault(client, []).append(now)

    def clear(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)


class _HTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _HTTPServer6(_HTTPServer):
    address_family = socket.AF_INET6


class WebServer:
    """Run the LAN page inside the service process."""

    IDLE_RELEASE = 45.0

    def __init__(self, hub, config: dict, *, host: str | None = None,
                 port: int | None = None, assets_dir: str | None = None):
        self.hub = hub
        self.config = dict(config)
        self.host = str(host if host is not None else
                         config.get("bind") or DEFAULT_BIND)
        self.port = int(port if port is not None else
                       config.get("port") or DEFAULT_PORT)
        self.assets = _load_assets(assets_dir)
        self.lock = threading.Lock()
        self.schedule_lock = threading.Lock()
        self.limiter = _Limiter()
        self.plug_last: dict[str, dict] = {}
        self.bulb_state: dict[int, dict] = {}
        self._httpd = None
        self._thread = None
        self._idle_timer = None
        self._idle_token = 0

    # -- lifecycle ----------------------------------------------------
    def start(self) -> "WebServer":
        if self.config.get("password_hash") and not self.config.get("secret"):
            # Older or hand-edited config files may lack the session secret.
            self.config["secret"] = secrets.token_hex(32)
        server_class = _HTTPServer6 if ":" in self.host else _HTTPServer
        server = server_class((self.host, self.port), _Handler)
        server.web = self
        self._httpd = server
        self.port = int(server.server_address[1])
        self._thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.25},
            name="plugbeacon-web", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        with self.lock:
            self._idle_token += 1
            timer = self._idle_timer
            self._idle_timer = None
        if timer is not None:
            timer.cancel()
        server = self._httpd
        self._httpd = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=3.0)

    @property
    def address(self) -> tuple[str, int]:
        server = self._httpd
        if server is not None:
            return server.server_address[:2]
        return (self.host, self.port)

    def urls(self) -> list[str]:
        return describe_urls({"bind": self.host}, self.port)

    def schedule_path(self) -> str:
        store = getattr(self.hub, "schedule_store", None)
        path = getattr(store, "path", None)
        if not path:
            raise _HttpError(500, "the service has no schedule file")
        return path

    # -- radio housekeeping -------------------------------------------
    def touch_mesh(self) -> None:
        """Release an idle GATT link once the phone stops sending commands."""
        with self.lock:
            self._idle_token += 1
            token = self._idle_token
            if self._idle_timer is not None:
                self._idle_timer.cancel()
            timer = threading.Timer(self.IDLE_RELEASE,
                                    self._release_if_idle, args=(token,))
            timer.daemon = True
            self._idle_timer = timer
            timer.start()

    def _release_if_idle(self, token: int) -> None:
        with self.lock:
            if token != self._idle_token or self._httpd is None:
                return
            self._idle_timer = None
        try:
            with self.hub.send_lock:
                self.hub.release_mesh_link("the web interface (idle)")
        except Exception as exc:
            _log(self, f"web interface could not release the mesh link: {exc}")
