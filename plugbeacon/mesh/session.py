"""Background mesh session owned by the PlugBeacon service.

The service is the only process that opens the mesh state file and the only
process that keeps a GATT proxy connection to a bulb.  This module wraps the
vendored mesh stack in a dedicated asyncio thread so the service's normal
request handlers never have to touch ``bleak`` directly.

One persistent proxy link is shared by every bulb: a mesh proxy relays to all
nodes in the network, and some adapters cannot service two proxy connections
at once.  Commands retarget that one link instead of connecting per bulb.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
from pathlib import Path

from plugbeacon import paths

#: How long a caller waits for the worker thread to open the state file.
START_TIMEOUT = 8.0
#: Default ceiling for one mesh operation from the service's point of view.
DEFAULT_TIMEOUT = 45.0


class MeshError(RuntimeError):
    """A mesh operation failed with a message safe to show to the user."""


_core_module = None


def _core():
    """Import the vendored stack lazily so a missing bleak cannot stop the
    Tuya service from starting."""
    global _core_module
    if _core_module is None:
        from plugbeacon.mesh import core as module

        _core_module = module
    return _core_module


def mesh_state_path() -> Path:
    override = paths.env("MESH_STATE")
    if override:
        return Path(override)
    return Path(paths.config_dir()) / "mesh.json"


def legacy_state_path() -> Path:
    """The state file used by the standalone LEDVANCE mesh project."""
    override = paths.env("MESH_LEGACY")
    if override:
        return Path(override)
    if os.name == "nt":
        base = (os.environ.get("LOCALAPPDATA")
                or os.environ.get("APPDATA")
                or os.path.expanduser("~"))
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser(
            "~/.config")
    return Path(base) / "bulbctl" / "state.json"


def import_legacy_state(target: Path | str | None = None) -> str:
    """Copy an existing standalone mesh state once, if PlugBeacon has none.

    Returns a short report (empty when there was nothing to do).  The copy is
    written with the same private permissions as a fresh state file; keys are
    never printed.
    """
    target = Path(target or mesh_state_path())
    source = legacy_state_path()
    if target.exists() or not source.is_file():
        return ""
    try:
        if source.resolve() == target.resolve():
            return ""
    except OSError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.importing")
    try:
        shutil.copy2(source, temporary)
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise MeshError(
            f"could not import the existing mesh state from {source}: {exc}"
        ) from exc
    return (
        f"imported existing mesh keys and bulbs from {source} "
        f"(the old mesh project should now stay closed)"
    )


def _friendly(exc: BaseException) -> str:
    text = str(exc).strip()
    return text or type(exc).__name__


def _plain(value):
    """Drop tuples and other non-JSON types from a status dictionary."""
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, bytes):
        return value.hex()
    return value


class MeshSession:
    """Owns the mesh state file, the asyncio loop and the proxy link."""

    def __init__(self, state_path: Path | str | None = None, log=None):
        self.state_path = Path(state_path or mesh_state_path())
        self._log_fn = log or (lambda _message: None)
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._state = None
        self._core = None
        self._link = None
        self._op_lock: asyncio.Lock | None = None
        self._ready = threading.Event()
        self._start_lock = threading.Lock()
        self._error = ""
        self._closed = False
        self._legacy_note = ""

    # -- lifecycle -------------------------------------------------------
    def log(self, message: str) -> None:
        try:
            self._log_fn(message)
        except Exception:
            pass

    def info(self) -> dict:
        """Non-blocking summary used by ``status``; never opens the radio."""
        data = {}
        if self._state is not None:
            try:
                data = self._state.data
            except Exception:
                data = {}
        elif self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
        devices = data.get("devices") if isinstance(data, dict) else None
        try:
            controller = (int(data.get("provisioner_addr", 0x0001))
                          if isinstance(data, dict) else None)
        except (TypeError, ValueError):
            controller = None
        return {
            "path": str(self.state_path),
            "available": not self._error and not self._closed,
            "started": self._state is not None,
            "error": self._error,
            "legacy_import": self._legacy_note,
            "bulbs": len(devices) if isinstance(devices, dict) else 0,
            "controller": controller,
            "connected": bool(self._link and self._link.connected),
        }

    def start(self, *, wait: bool = True) -> dict:
        """Start the worker thread and open the state file."""
        with self._start_lock:
            if self._closed:
                raise MeshError("the mesh session has been closed")
            if self._thread is not None and self._thread.is_alive():
                error = self._error
            else:
                self._ready.clear()
                self._error = ""
                self._thread = threading.Thread(
                    target=self._run, name="plugbeacon-mesh", daemon=True)
                self._thread.start()
                error = ""
        if wait and not self._ready.wait(START_TIMEOUT):
            raise MeshError("the mesh worker did not start in time")
        if self._error:
            raise MeshError(self._error)
        return self.info()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        if self._closed:
            self._ready.set()
            loop.close()
            self._loop = None
            return
        state = None
        try:
            core = _core()
            self._core = core
            self._legacy_note = import_legacy_state(self.state_path)
            if self._legacy_note:
                self.log(self._legacy_note)
            state = core.State(self.state_path)
            self._state = state
            self._op_lock = asyncio.Lock()
            self.log(
                f"mesh state {self.state_path} "
                f"({len(state.devices)} bulb(s), controller "
                f"0x{int(state.data.get('provisioner_addr', 1)):04x})")
            self._ready.set()
            loop.run_forever()
        except Exception as exc:
            self._error = _friendly(exc)
            self._state = None
            self.log(f"mesh unavailable: {self._error}")
            self._ready.set()
        finally:
            try:
                pending = [task for task in asyncio.all_tasks(loop)
                           if not task.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass
            if state is not None:
                try:
                    state.release()
                except Exception:
                    pass
            self._state = None
            self._link = None
            self._loop = None

    def stop(self) -> None:
        with self._start_lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        # A worker created a moment ago may not have published its loop yet.
        if thread is not None and thread.is_alive() and self._loop is None:
            self._ready.wait(START_TIMEOUT)
        loop = self._loop
        if thread is not None and thread.is_alive() and loop is not None:
            try:
                future = asyncio.run_coroutine_threadsafe(
                    self._close_all(), loop)
                future.result(5.0)
            except Exception:
                pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
            thread.join(timeout=5.0)
        self._state = None

    # -- async plumbing --------------------------------------------------
    async def _close_all(self) -> None:
        link, self._link = self._link, None
        if link is not None:
            try:
                await asyncio.wait_for(link.close(), timeout=5.0)
            except Exception:
                pass

    async def _link_for(self, unicast: int):
        if self._link is not None and self._link.connected:
            self._link.set_target(unicast)
            return self._link
        stale, self._link = self._link, None
        if stale is not None:
            try:
                await asyncio.wait_for(stale.close(), timeout=2.0)
            except Exception:
                pass
        link = self._core.Link(self._state, unicast, log_fn=self.log)
        self._link = link
        try:
            await link.connect()
        except Exception:
            if self._link is link:
                self._link = None
            try:
                await asyncio.wait_for(link.close(), timeout=2.0)
            except Exception:
                pass
            raise
        return link

    async def _drop(self) -> None:
        await self._close_all()

    def _submit(self, coroutine, timeout: float = DEFAULT_TIMEOUT):
        try:
            self.start()
        except Exception:
            coroutine.close()
            raise
        loop = self._loop
        if loop is None or not loop.is_running():
            coroutine.close()
            raise MeshError(self._error or "the mesh worker is not running")
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, loop)
        except Exception:
            coroutine.close()
            raise
        try:
            return future.result(timeout)
        except TimeoutError as exc:
            if future.done():
                raise MeshError(_friendly(exc)) from exc
            future.cancel()
            raise MeshError(
                f"mesh operation timed out after {timeout:.0f}s") from exc
        except Exception as exc:
            raise MeshError(_friendly(exc)) from exc

    # -- operations ------------------------------------------------------
    def devices(self) -> list[dict]:
        async def _devices():
            return self._state.snapshot()

        return self._submit(_devices(), timeout=10.0)

    def status(self, unicast: int) -> dict:
        async def _status():
            async with self._op_lock:
                link = await self._link_for(unicast)
                try:
                    result = await link.status()
                except Exception:
                    await self._drop()
                    raise
                try:
                    result["name"] = self._state.device(unicast).get("name")
                except KeyError:
                    result["name"] = f"0x{unicast:04x}"
                return _plain(result)

        return self._submit(_status())

    def control(self, unicast: int, action: str, value=None) -> dict:
        if action not in ("power", "level", "temperature", "colour",
                          "hue_sat"):
            raise MeshError(f"unknown mesh action {action!r}")

        async def _control():
            async with self._op_lock:
                link = await self._link_for(unicast)
                try:
                    await self._apply(link, action, value)
                except Exception:
                    self.log("mesh connection lost, reconnecting…")
                    await self._drop()
                    link = await self._link_for(unicast)
                    try:
                        await self._apply(link, action, value)
                    except Exception:
                        await self._drop()
                        raise
                try:
                    result = await link.status()
                except Exception:
                    await self._drop()
                    raise
                try:
                    result["name"] = self._state.device(unicast).get("name")
                except KeyError:
                    result["name"] = f"0x{unicast:04x}"
                return _plain(result)

        return self._submit(_control(), timeout=60.0)

    async def _apply(self, link, action: str, value) -> None:
        if action == "power":
            await link.set_power(bool(value))
        elif action == "level":
            await link.set_level(int(value))
        elif action == "temperature":
            await link.set_temperature(int(value))
        elif action == "colour":
            await link.set_colour(str(value))
        elif action == "hue_sat":
            hue, saturation = value
            await link.set_colour_hs(int(hue), int(saturation))
        else:  # pragma: no cover - validated before the link is opened
            raise MeshError(f"unknown mesh action {action!r}")

    async def _apply_step(self, link, action: str, value) -> None:
        if action == "on":
            action, value = "power", True
        elif action == "off":
            action, value = "power", False
        await self._apply(link, action, value)

    @staticmethod
    def _normalise_steps(value) -> list[tuple[str, object]]:
        """Validate a multi-step bulb action before opening the link."""
        if isinstance(value, dict):
            value = [value]
        if not isinstance(value, (list, tuple)) or not value:
            raise MeshError("multi action needs at least one step")
        steps: list[tuple[str, object]] = []
        for step in value:
            if isinstance(step, dict):
                action = str(step.get("action") or "").strip().lower()
                item = step.get("value")
            elif isinstance(step, (list, tuple)) and len(step) == 2:
                action = str(step[0] or "").strip().lower()
                item = step[1]
            else:
                raise MeshError("each step must be {action, value}")
            if action not in ("on", "off", "level", "temperature", "colour"):
                raise MeshError(f"unknown mesh step action {action!r}")
            if action == "level":
                try:
                    item = int(item)
                except (TypeError, ValueError) as exc:
                    raise MeshError(
                        "brightness must be a whole percentage 0..100") from exc
                if not 0 <= item <= 100:
                    raise MeshError("brightness must be between 0 and 100%")
            elif action == "temperature":
                try:
                    item = int(item)
                except (TypeError, ValueError) as exc:
                    raise MeshError(
                        "colour temperature must be between 1000 and 10000 K"
                    ) from exc
                if not 1000 <= item <= 10000:
                    raise MeshError(
                        "colour temperature must be between 1000 and 10000 K")
            elif action == "colour":
                item = str(item or "").strip().lower()
                if (len(item) != 7 or not item.startswith("#")
                        or any(char not in "0123456789abcdef"
                               for char in item[1:])):
                    raise MeshError("colour must be written as #rrggbb")
            else:
                item = None
            steps.append((action, item))
        return steps

    def apply(self, targets, action: str, value=None) -> dict:
        """Apply one action to several bulbs, tolerating individual failures.

        ``targets`` uses the schedule notation: ``["*"]`` means every bulb in
        the mesh, otherwise a list of ``0x0002``-style addresses.  A bulb that
        was forgotten (or is out of range) is reported in the results instead
        of stopping the rest of the list.

        ``action="multi"`` applies an ordered list of ``{action, value}``
        steps to each bulb over the same link, so one schedule entry can set
        brightness, colour temperature, and colour together.
        """
        if action not in ("power", "level", "temperature", "colour",
                          "hue_sat", "on", "off", "multi"):
            raise MeshError(f"unknown mesh action {action!r}")
        steps = None
        if action == "multi":
            # Validate before starting the worker or opening a GATT link.
            steps = self._normalise_steps(value)
        elif action == "on":
            action, value = "power", True
        elif action == "off":
            action, value = "power", False
        self.start()

        devices = self._state.devices
        if isinstance(targets, str):
            items = [targets]
        else:
            items = [str(item) for item in (targets or ["*"])]
        unicasts: list[int] = []
        missing: list[dict] = []
        if not items or "*" in items:
            unicasts = sorted(int(key, 16) for key in devices)
        else:
            for text in items:
                try:
                    unicast = (int(text, 16) if text.lower().startswith("0x")
                               else int(text, 10))
                except (TypeError, ValueError):
                    missing.append({"unicast": None, "name": text, "ok": False,
                                    "error": f"{text!r} is not a mesh address"})
                    continue
                if f"0x{unicast:04x}" not in devices:
                    missing.append({"unicast": unicast,
                                    "name": f"0x{unicast:04x}", "ok": False,
                                    "error": "that bulb is not in the mesh"})
                    continue
                if unicast not in unicasts:
                    unicasts.append(unicast)
        if not unicasts:
            raise MeshError(
                missing[0]["error"] if missing else "the mesh has no bulbs")

        timeout = max(90.0, 70.0 * len(unicasts) * max(1, len(steps or ())))

        async def _apply_all():
            async with self._op_lock:
                results = []
                for unicast in unicasts:
                    entry = self._state.device(unicast)
                    name = entry.get("name") or f"0x{unicast:04x}"
                    try:
                        link = await self._link_for(unicast)
                        if steps is None:
                            await self._apply(link, action, value)
                        else:
                            for step_action, step_value in steps:
                                await self._apply_step(
                                    link, step_action, step_value)
                    except Exception as exc:
                        await self._drop()
                        results.append({"unicast": unicast, "name": name,
                                        "ok": False,
                                        "error": _friendly(exc)})
                        continue
                    results.append({"unicast": unicast, "name": name,
                                    "ok": True})
                return {
                    "results": results + missing,
                    "applied": sum(1 for item in results if item["ok"]),
                    "failed": sum(1 for item in results if not item["ok"])
                              + len(missing),
                }

        return self._submit(_apply_all(), timeout=timeout)

    def apply_steps(self, targets, steps) -> dict:
        """Apply an ordered list of bulb steps to several bulbs."""
        return self.apply(targets, "multi", steps)

    def scan(self, seconds: float = 10.0) -> dict:
        """List unprovisioned bulbs and reachable proxies."""
        self.start()

        async def _scan():
            async with self._op_lock:
                await self._drop()
                return _plain(await self._core.scan(
                    self._state, timeout=max(3.0, min(30.0, seconds))))

        return self._submit(_scan(), timeout=seconds + 30.0)

    def provision(self, name: str = "Bulb",
                  uuid: str | None = None) -> dict:
        """Provision a factory-reset bulb and bind its control models."""
        self.start()

        async def _provision():
            async with self._op_lock:
                await self._drop()
                unicast = await self._core.provision(
                    self._state, uuid=uuid, name=name, log_fn=self.log)
                entry = self._state.device(unicast)
                return {
                    "unicast": unicast,
                    "name": entry.get("name") or name,
                    "bound_models": list(entry.get("bound_models") or []),
                    "devices": _plain(self._state.snapshot()),
                }

        return self._submit(_provision(), timeout=300.0)

    def release(self) -> dict:
        """Drop the proxy link so the radio is free for another program."""
        self.start()

        async def _release():
            async with self._op_lock:
                await self._drop()

        self._submit(_release(), timeout=20.0)
        return self.info()

    def export(self, path: str, *, kind: str = "mesh",
               unicast: int | None = None) -> dict:
        self.start()

        async def _export():
            async with self._op_lock:
                summary = self._core.export_config(
                    self._state, path, kind=kind, unicast=unicast)
                return {"summary": summary, "path": str(path)}

        result = self._submit(_export(), timeout=15.0)
        self.log(result["summary"])
        return result

    def import_package(self, path: str, *, replace: bool = False) -> dict:
        self.start()

        async def _import():
            async with self._op_lock:
                try:
                    if os.path.getsize(path) > 4 * 1024 * 1024:
                        raise MeshError(
                            f"{path} is too large to be a mesh backup")
                    with open(path, "r", encoding="utf-8") as handle:
                        package = json.load(handle)
                except OSError as exc:
                    raise MeshError(f"cannot read {path}: {exc}") from exc
                except ValueError as exc:
                    raise MeshError(
                        f"{path} is not valid JSON: {exc}") from exc
                await self._drop()
                summary = self._core.apply_config(
                    self._state, package, replace=replace)
                return {
                    "summary": summary,
                    "devices": self._state.snapshot(),
                }

        result = self._submit(_import(), timeout=30.0)
        self.log(result["summary"])
        return result

    def forget(self, unicast: int) -> dict:
        self.start()

        async def _forget():
            async with self._op_lock:
                await self._drop()
                self._state.remove(unicast)
                return {"devices": self._state.snapshot()}

        return self._submit(_forget(), timeout=10.0)

    def rename(self, unicast: int, name: str) -> dict:
        """Rename a bulb in the local mesh list (no radio traffic)."""
        name = str(name or "").strip()
        if not name:
            raise MeshError("the bulb name cannot be empty")
        self.start()

        async def _rename():
            async with self._op_lock:
                self._state.rename(int(unicast), name)
                return {
                    "unicast": int(unicast),
                    "name": name,
                    "devices": self._state.snapshot(),
                }

        return self._submit(_rename(), timeout=10.0)

    def set_controller(self, value) -> dict:
        """Change this computer's mesh source address and replay space.

        No bulb is re-provisioned.  The proxy link is dropped first because
        its existing messages use the old source address; the next status or
        control reconnects with the new one.
        """
        self.start()

        async def _set():
            async with self._op_lock:
                if isinstance(value, str):
                    address = self._core.parse_unicast(value)
                elif isinstance(value, bool) or not isinstance(value, int):
                    raise MeshError(
                        "controller address must be text such as 0x7fff "
                        "or an integer")
                else:
                    address = value
                await self._drop()
                summary = self._core.set_controller_address(
                    self._state, address)
                return {"summary": summary, "mesh": self.info()}

        result = self._submit(_set(), timeout=20.0)
        self.log(result["summary"])
        return result
