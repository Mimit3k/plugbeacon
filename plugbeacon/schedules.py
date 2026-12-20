"""Persistent schedules for the PlugBeacon background service.

A schedule is a weekly wall-clock rule:

    on/off at HH:MM on selected weekdays, for all plugs or selected MACs;
    on/off/brightness/temperature/colour for mesh bulbs, optionally combining
    several bulb settings in one entry (for example brightness + colour).

The service reloads the file whenever it changes, so the GUI and the headless
CLI can edit schedules without talking to the daemon.

This module deliberately does not import :mod:`plugbeacon.mesh`.  The headless
CLI runs with the system ``python3`` (which may be older than the mesh stack
requires), so mesh values are validated here with plain string/range checks and
the service performs the actual Bluetooth work.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from plugbeacon import paths

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None

FORMAT = "plugbeacon-schedules"
VERSION = 3
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
KINDS = ("plug", "mesh")
MESH_ACTIONS = ("on", "off", "level", "temperature", "colour")
_COLOUR = re.compile(r"#[0-9a-fA-F]{6}\Z")
_LOCAL_ZONE = None


def default_schedule_path() -> str:
    override = paths.env("SCHEDULES")
    if override:
        return override
    return paths.config_path("schedules.json")


def local_zone():
    """Best-effort local IANA timezone, so DST changes are handled."""
    global _LOCAL_ZONE
    if _LOCAL_ZONE is not None:
        return _LOCAL_ZONE
    key = paths.env("TZ") or os.environ.get("TZ")
    if key and ZoneInfo is not None:
        try:
            _LOCAL_ZONE = ZoneInfo(key)
            return _LOCAL_ZONE
        except Exception:
            pass
    if ZoneInfo is not None and os.name != "nt":
        try:
            with open("/etc/localtime", "rb") as handle:
                _LOCAL_ZONE = ZoneInfo.from_file(handle)
                return _LOCAL_ZONE
        except Exception:
            pass
    _LOCAL_ZONE = datetime.now().astimezone().tzinfo
    return _LOCAL_ZONE


def parse_days(text: str) -> list[int]:
    """Parse ``daily``, ``weekdays``, ``weekends``, or ``mon,tue``/``0,1``."""
    value = str(text or "").strip().lower()
    if not value or value in ("daily", "everyday", "all"):
        return list(range(7))
    if value == "weekdays":
        return [0, 1, 2, 3, 4]
    if value == "weekends":
        return [5, 6]
    names = {name.lower(): index for index, name in enumerate(DAY_NAMES)}
    names.update({name.lower()[:3]: index for index, name in enumerate(DAY_NAMES)})
    result = []
    for part in value.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if part in names:
            result.append(names[part])
        elif part.isdigit() and 0 <= int(part) <= 6:
            result.append(int(part))
        else:
            raise ValueError(f"unknown day: {part}")
    if not result:
        raise ValueError("no days selected")
    return sorted(set(result))


def format_days(days) -> str:
    days = sorted(set(int(day) for day in days))
    if days == list(range(7)):
        return "daily"
    if days == [0, 1, 2, 3, 4]:
        return "weekdays"
    if days == [5, 6]:
        return "weekends"
    return ", ".join(DAY_NAMES[day] for day in days)


def parse_unicast(text) -> int:
    """Parse ``0x0002`` or ``2`` without importing the mesh package."""
    value = str(text or "").strip()
    if not value:
        raise ValueError("mesh targets must be 0x0002 or *")
    try:
        number = int(value, 16) if value.lower().startswith("0x") else int(
            value, 10)
    except ValueError as exc:
        raise ValueError(
            f"{value!r} is not a mesh address; use 0x0002") from exc
    if not 0x0001 <= number <= 0x7FFF:
        raise ValueError("mesh address must be between 0x0001 and 0x7fff")
    return number


def _mesh_target(text) -> str:
    value = str(text or "").strip()
    if value == "*":
        return "*"
    return f"0x{parse_unicast(value):04x}"


def _mesh_value(action: str, value):
    if action in ("on", "off"):
        return None
    if action == "level":
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("brightness must be a whole percentage 0..100") from exc
        if not 0 <= number <= 100:
            raise ValueError("brightness must be between 0 and 100%")
        return number
    if action == "temperature":
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "colour temperature must be Kelvin between 1000 and 10000") from exc
        if not 1000 <= number <= 10000:
            raise ValueError(
                "colour temperature must be between 1000 and 10000 K")
        return number
    if action == "colour":
        text = str(value or "").strip().lower()
        if not _COLOUR.match(text):
            raise ValueError("colour must be written as #rrggbb")
        return text
    raise ValueError(
        "mesh action must be on, off, level, temperature, or colour")


def _validate_time(value: str) -> tuple[int, int]:
    text = str(value or "").strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise ValueError("time must be HH:MM")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValueError("time must be HH:MM") from exc
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("time must be between 00:00 and 23:59")
    return hour, minute


@dataclass
class Schedule:
    name: str
    action: str
    at: str
    days: list[int]
    targets: list[str] = field(default_factory=lambda: ["*"])
    kind: str = "plug"
    value: object = None
    steps: list[dict] = field(default_factory=list)
    enabled: bool = True
    repeats: int = 6
    hold: float = 0.4
    grace_minutes: int = 30
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def __post_init__(self):
        self.name = str(self.name or "Schedule").strip() or "Schedule"
        self.kind = str(self.kind or "plug").strip().lower()
        if self.kind not in KINDS:
            raise ValueError("kind must be 'plug' or 'mesh'")
        self.action = str(self.action).lower()
        if self.kind == "plug":
            if self.action not in ("on", "off"):
                raise ValueError("action must be 'on' or 'off'")
            if self.steps:
                raise ValueError(
                    "steps are only supported for mesh bulb schedules")
            self.value = None
            self.steps = []
        else:
            if self.action not in MESH_ACTIONS:
                raise ValueError(
                    "mesh action must be on, off, level, temperature, or colour")
            supplied = [self._normalise_step(step)
                        for step in (self.steps or [])]
            if supplied and supplied[0]["action"] == self.action:
                # A full step list was supplied: its first item is the
                # primary action, and wins over the legacy value argument.
                primary = supplied.pop(0)
                self.action = primary["action"]
                self.value = primary["value"]
            else:
                self.value = _mesh_value(self.action, self.value)
                primary = {"action": self.action, "value": self.value}
            merged = [primary]
            for step in supplied:
                for existing in merged:
                    if existing["action"] == step["action"]:
                        existing["value"] = step["value"]
                        break
                else:
                    merged.append(step)
            self.steps = merged
        hour, minute = _validate_time(self.at)
        self.at = f"{hour:02d}:{minute:02d}"
        self.days = sorted({int(day) for day in self.days})
        if not self.days or any(day < 0 or day > 6 for day in self.days):
            raise ValueError("days must contain 0..6")
        self.targets = [str(target) for target in (self.targets or ["*"])]
        if not self.targets:
            self.targets = ["*"]
        if self.kind == "mesh":
            self.targets = [_mesh_target(target) for target in self.targets]
            if "*" in self.targets:
                self.targets = ["*"]
        self.repeats = int(self.repeats)
        if not 1 <= self.repeats <= 12:
            raise ValueError("repeats must be between 1 and 12")
        self.hold = float(self.hold)
        if not 0.05 <= self.hold <= 5.0:
            raise ValueError("hold must be between 0.05 and 5 seconds")
        self.grace_minutes = int(self.grace_minutes)
        if not 0 <= self.grace_minutes <= 1440:
            raise ValueError("grace must be between 0 and 1440 minutes")
        self.enabled = bool(self.enabled)
        self.id = str(self.id or uuid.uuid4().hex[:12])

    @staticmethod
    def _normalise_step(step) -> dict:
        """Validate one ``{action, value}`` bulb step."""
        if isinstance(step, dict):
            action = str(step.get("action") or "").strip().lower()
            value = step.get("value")
        elif isinstance(step, (list, tuple)) and len(step) == 2:
            action = str(step[0] or "").strip().lower()
            value = step[1]
        else:
            raise ValueError("steps must contain {action, value} objects")
        if action not in MESH_ACTIONS:
            raise ValueError(
                "mesh action must be on, off, level, temperature, or colour")
        return {"action": action, "value": _mesh_value(action, value)}

    @property
    def plug_value(self) -> int:
        """The Tuya DP value for a plug schedule."""
        return 1 if self.action == "on" else 0

    def all_steps(self) -> list[dict]:
        """Every bulb action in execution order (empty for plug schedules)."""
        if self.kind != "mesh":
            return []
        return [dict(step) for step in self.steps]

    def scheduled_action(self):
        """Return the ``(action, value)`` pair a runner should execute."""
        if self.kind == "mesh" and len(self.steps) > 1:
            return "multi", self.all_steps()
        return self.action, self.value

    @staticmethod
    def _step_text(step: dict) -> str:
        action = str(step.get("action") or "")
        value = step.get("value")
        if action == "level":
            return f"{int(value)}%"
        if action == "temperature":
            return f"{int(value)} K"
        if action == "colour":
            return str(value)
        return action.upper()

    def describe_action(self) -> str:
        """A short label for tables and log lines."""
        if self.kind == "mesh":
            return " + ".join(self._step_text(step) for step in self.steps)
        return self.action.upper()

    def value_text(self) -> str:
        """The value as the CLI/show formats accept it."""
        if self.value is None:
            return ""
        return str(self.value)

    def hour_minute(self) -> tuple[int, int]:
        return _validate_time(self.at)

    def _candidate(self, day, hour: int, minute: int) -> datetime:
        zone = local_zone()
        return datetime(day.year, day.month, day.day, hour, minute,
                        tzinfo=zone)

    def next_after(self, after: datetime | None = None) -> datetime | None:
        if not self.enabled:
            return None
        zone = local_zone()
        after = after or datetime.now(zone)
        if after.tzinfo is None:
            after = after.replace(tzinfo=zone)
        else:
            after = after.astimezone(zone)
        hour, minute = self.hour_minute()
        for offset in range(8):
            day = (after + timedelta(days=offset)).date()
            if day.weekday() not in self.days:
                continue
            candidate = self._candidate(day, hour, minute)
            if candidate > after:
                return candidate
        return None

    def previous_before(self, before: datetime | None = None) -> datetime | None:
        if not self.enabled:
            return None
        zone = local_zone()
        before = before or datetime.now(zone)
        if before.tzinfo is None:
            before = before.replace(tzinfo=zone)
        else:
            before = before.astimezone(zone)
        hour, minute = self.hour_minute()
        for offset in range(8):
            day = (before - timedelta(days=offset)).date()
            if day.weekday() not in self.days:
                continue
            candidate = self._candidate(day, hour, minute)
            if candidate <= before:
                return candidate
        return None

    def to_json(self) -> dict:
        data = {
            "id": self.id,
            "name": self.name,
            "enabled": self.enabled,
            "kind": self.kind,
            "action": self.action,
            "value": self.value,
            "time": self.at,
            "days": list(self.days),
            "targets": list(self.targets),
            "repeats": self.repeats,
            "hold": self.hold,
            "grace_minutes": self.grace_minutes,
        }
        if self.kind == "mesh" and len(self.steps) > 1:
            data["steps"] = self.all_steps()
        return data

    @classmethod
    def from_json(cls, data: dict) -> "Schedule":
        return cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            name=str(data.get("name") or "Schedule"),
            kind=str(data.get("kind") or "plug"),
            action=str(data.get("action") or "on"),
            value=data.get("value"),
            steps=data.get("steps") or [],
            at=str(data.get("time") or data.get("at") or "00:00"),
            days=list(data.get("days") or []),
            targets=list(data.get("targets") or ["*"]),
            enabled=bool(data.get("enabled", True)),
            repeats=int(data.get("repeats", 6)),
            hold=float(data.get("hold", 0.4)),
            grace_minutes=int(data.get("grace_minutes", 30)),
        )


class ScheduleStore:
    """Read/write the schedule file atomically."""

    def __init__(self, path: str | None = None):
        self.path = path or default_schedule_path()
        self.schedules: list[Schedule] = []
        self.load()

    def load(self) -> list[Schedule]:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            self.schedules = []
            return []
        except (OSError, ValueError, json.JSONDecodeError):
            self.schedules = []
            return []
        entries = data.get("schedules", []) if isinstance(data, dict) else data
        schedules = []
        for entry in entries or []:
            try:
                schedules.append(Schedule.from_json(entry))
            except (TypeError, ValueError):
                continue
        self.schedules = schedules
        return schedules

    def mtime(self) -> float | None:
        try:
            return os.path.getmtime(self.path)
        except OSError:
            return None

    def save(self) -> None:
        payload = {
            "format": FORMAT,
            "version": VERSION,
            "schedules": [schedule.to_json() for schedule in self.schedules],
        }
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        temporary = self.path + ".tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                             0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)

    def all(self) -> list[Schedule]:
        return list(self.schedules)

    def get(self, schedule_id: str) -> Schedule | None:
        for schedule in self.schedules:
            if schedule.id == schedule_id:
                return schedule
        return None

    def upsert(self, schedule: Schedule) -> Schedule:
        for index, current in enumerate(self.schedules):
            if current.id == schedule.id:
                self.schedules[index] = schedule
                self.save()
                return schedule
        self.schedules.append(schedule)
        self.save()
        return schedule

    def remove(self, schedule_id: str) -> bool:
        before = len(self.schedules)
        self.schedules = [s for s in self.schedules if s.id != schedule_id]
        if len(self.schedules) == before:
            return False
        self.save()
        return True

    def set_enabled(self, schedule_id: str, enabled: bool) -> bool:
        schedule = self.get(schedule_id)
        if schedule is None:
            return False
        schedule.enabled = bool(enabled)
        self.save()
        return True

    def next_overall(self, after: datetime | None = None):
        best = None
        for schedule in self.schedules:
            if not schedule.enabled:
                continue
            candidate = schedule.next_after(after)
            if candidate is not None and (best is None or candidate < best[1]):
                best = (schedule, candidate)
        return best


def describe_targets(targets) -> str:
    targets = list(targets or ["*"])
    if "*" in targets:
        return "all"
    if len(targets) == 1:
        return targets[0]
    return f"{len(targets)} devices"


def stamp(moment: datetime | None) -> str:
    return moment.strftime("%Y-%m-%d %H:%M") if moment else "—"
