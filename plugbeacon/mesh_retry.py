"""Per-device retries for scheduled actions.

A scheduled run can fail for one device while the others succeed.  This module
keeps one pending retry per device, due once a minute from the original
trigger.  A newer schedule trigger for a device replaces its pending action and
restarts the cadence; retries for other devices are left alone.

The manager is deliberately key-agnostic: mesh bulbs use integer unicast
addresses and Tuya plugs use normalised MAC strings.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, replace

RETRY_INTERVAL = 60.0


@dataclass
class RetryEntry:
    key: object
    action: str
    value: object
    source: str
    generation: int
    due: float
    attempts: int = 1
    error: str = ""
    params: dict | None = None

    @property
    def unicast(self) -> object:
        """Backwards-compatible name for mesh callers."""
        return self.key


def _entry_key(item: dict):
    for name in ("key", "unicast", "mac"):
        if name in item and item[name] is not None:
            return item[name]
    return None


def _outcomes(result: dict | None) -> dict[object, tuple[bool, str]]:
    outcomes: dict[object, tuple[bool, str]] = {}
    for item in (result or {}).get("results") or []:
        key = _entry_key(item)
        if key is None:
            continue
        outcomes[key] = (bool(item.get("ok")), str(item.get("error") or ""))
    return outcomes


def _normalise(key):
    """Return the stable dictionary key used for a retry entry."""
    return key


class RetryManager:
    """Run failed scheduled actions again once a minute.

    ``apply`` is called as ``apply(keys, action, value, source, guards)`` and
    must re-check ``guards`` after it acquires the radio lock, so a trigger
    that arrived while a retry was waiting cannot let the old action run
    afterwards.  ``release`` is called after each retry attempt to free any
    long-lived link (the mesh GATT proxy).
    """

    def __init__(self, apply, *, release=None, log=None,
                 interval: float = RETRY_INTERVAL, clock=None,
                 autostart: bool = True, name: str = "plugbeacon-retry"):
        self._apply = apply
        self._release = release
        self._log = log or (lambda _message: None)
        self.interval = max(1.0, float(interval))
        self._clock = clock or time.monotonic
        self._autostart = autostart
        self._name = name
        self._cond = threading.Condition()
        self._entries: dict[object, RetryEntry] = {}
        self._generations: dict[object, int] = {}
        self._thread: threading.Thread | None = None
        self._stopping = False

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            self._thread = threading.Thread(
                target=self._run, name=self._name, daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._cond:
            self._stopping = True
            self._cond.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
        with self._cond:
            if self._thread is thread and (
                    thread is None or not thread.is_alive()):
                self._thread = None
            self._entries.clear()

    # -- scheduling ------------------------------------------------------
    def pending(self) -> dict[object, tuple[str, object, float]]:
        with self._cond:
            return {key: (entry.action, entry.value, entry.due)
                    for key, entry in self._entries.items()}

    def snapshot(self) -> list[dict]:
        """Describe the pending retries, earliest first."""
        now = self._clock()
        with self._cond:
            entries = [replace(entry) for entry in self._entries.values()]
        entries.sort(key=lambda entry: (entry.due, str(entry.key)))
        items = []
        for entry in entries:
            item = {
                "key": entry.key,
                "action": entry.action,
                "value": entry.value,
                "source": entry.source,
                "due_in": round(max(0.0, entry.due - now), 1),
                "attempts": int(entry.attempts),
                "error": entry.error,
            }
            if isinstance(entry.key, int):
                item["unicast"] = entry.key
            if entry.params:
                item["params"] = dict(entry.params)
            items.append(item)
        return items

    def current(self, guards: dict[object, int]) -> list[object]:
        with self._cond:
            return sorted(
                (key for key, generation in guards.items()
                 if self._generations.get(key) == generation),
                key=str)

    def begin_trigger(self, keys, now: float | None = None):
        """Cancel old retries for these devices and return guard tokens."""
        moment = self._clock() if now is None else float(now)
        guards: dict[object, int] = {}
        with self._cond:
            for value in keys:
                key = _normalise(value)
                generation = self._generations.get(key, 0) + 1
                self._generations[key] = generation
                self._entries.pop(key, None)
                guards[key] = generation
            self._cond.notify_all()
        return guards, moment

    def cancel(self, keys) -> int:
        """Drop pending retries without starting a new action."""
        removed = 0
        with self._cond:
            for value in keys:
                key = _normalise(value)
                self._generations[key] = (
                    self._generations.get(key, 0) + 1)
                if self._entries.pop(key, None) is not None:
                    removed += 1
            self._cond.notify_all()
        return removed

    def cancel_all(self) -> int:
        with self._cond:
            removed = len(self._entries)
            for key in list(self._generations):
                self._generations[key] += 1
            self._entries.clear()
            self._cond.notify_all()
        return removed

    def finish_trigger(self, guards: dict[object, int], action: str, value,
                       source: str, triggered_at: float, *,
                       result: dict | None = None,
                       error: str = "", params: dict | None = None
                       ) -> list[object]:
        """Queue retries for the devices that failed the initial run.

        Returns the keys queued by this trigger, so the caller can report
        them.  Devices replaced by a newer trigger are skipped.
        """
        outcomes = _outcomes(result)
        now = self._clock()
        queued: list[object] = []
        with self._cond:
            for key, generation in guards.items():
                if self._generations.get(key) != generation:
                    continue
                outcome = outcomes.get(key)
                if outcome is None:
                    outcome = (False, error or "no answer")
                if outcome[0]:
                    continue
                due = float(triggered_at) + self.interval
                while due <= now:
                    due += self.interval
                self._entries[key] = RetryEntry(
                    key=key, action=action, value=value,
                    source=source, generation=generation, due=due,
                    error=outcome[1],
                    params=dict(params) if params else None)
                queued.append(key)
            self._cond.notify_all()
        if queued and self._autostart and not self._stopping:
            self.start()
        return queued

    def complete(self, entries, result: dict | None, *,
                 error: str = "", now: float | None = None) -> None:
        """Apply a retry result: keep retrying or stop on success."""
        moment = self._clock() if now is None else float(now)
        outcomes = _outcomes(result)
        with self._cond:
            for entry in entries:
                current = self._entries.get(entry.key)
                if current is None or \
                        current.generation != entry.generation:
                    continue
                outcome = outcomes.get(entry.key)
                if outcome is None:
                    if error:
                        outcome = (False, error)
                    else:
                        # The guarded run skipped this device because a newer
                        # trigger replaced its retry; forget it.
                        self._entries.pop(entry.key, None)
                        continue
                if outcome[0]:
                    self._entries.pop(entry.key, None)
                    # Invalidate any copy of this retry still in flight.
                    self._generations[entry.key] = (
                        entry.generation + 1)
                else:
                    due = current.due + self.interval
                    while due <= moment:
                        due += self.interval
                    current.due = due
                    current.attempts += 1
                    current.error = outcome[1]
            self._cond.notify_all()

    # -- worker ----------------------------------------------------------
    def run_due(self, now: float | None = None) -> int:
        """Run the retries that are due at ``now``; returns how many."""
        moment = self._clock() if now is None else float(now)
        with self._cond:
            due = [replace(entry) for entry in self._entries.values()
                   if entry.due <= moment]
        if not due:
            return 0
        groups: dict[tuple, list[RetryEntry]] = {}
        for entry in due:
            key = (entry.action, repr(entry.value), entry.source,
                   repr(entry.params or {}))
            groups.setdefault(key, []).append(entry)
        for entries in groups.values():
            action = entries[0].action
            value = entries[0].value
            params = dict(entries[0].params) if entries[0].params else None
            guards = {entry.key: entry.generation for entry in entries}
            keys = [entry.key for entry in entries]
            retry_source = f"{entries[0].source} (retry)"
            result = None
            error = ""
            try:
                if params:
                    result = self._apply(keys, action, value, retry_source,
                                         guards, params)
                else:
                    result = self._apply(keys, action, value, retry_source,
                                         guards)
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                self._log(f"{retry_source}: {error}")
            finally:
                self._release_quietly()
            self.complete(entries, result, error=error, now=moment)
        return len(due)

    def _run(self) -> None:
        while True:
            with self._cond:
                if self._stopping:
                    return
                now = self._clock()
                if self._entries:
                    wait = min(entry.due
                               for entry in self._entries.values()) - now
                    if wait > 0:
                        self._cond.wait(wait)
                        continue
                else:
                    self._cond.wait()
                    continue
            self.run_due(now)

    def _release_quietly(self) -> None:
        if self._release is None:
            return
        try:
            self._release("a mesh retry run")
        except Exception as exc:
            self._log(f"could not release the mesh link after a retry: {exc}")


# Kept for callers written before plug retries were added.
MeshRetryManager = RetryManager
