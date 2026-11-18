"""Filesystem locations, environment lookups, and the GlobePlug migration.

All user data lives outside the code directory, so replacing or moving the
project never touches saved keys or schedules.  This module centralises the
paths and keeps the old ``GLOBEPLUG_*`` environment variables working.

On the first run after the rename, an existing ``globeplug`` configuration
directory is copied to the new ``plugbeacon`` location (devices, schedules, and
the radio choice).  Service state and the tray lock are deliberately left
behind: they are per-run and would be stale on the new installation.

Set ``PLUGBEACON_NO_MIGRATE=1`` to skip the copy, for example when you want a
completely fresh configuration.
"""
from __future__ import annotations

import os
import shutil
import time

APP_NAME = "PlugBeacon"
APP_SLUG = "plugbeacon"
ENV_PREFIX = "PLUGBEACON"

LEGACY_APP_NAME = "GlobePlug"
LEGACY_APP_SLUG = "globeplug"
LEGACY_ENV_PREFIX = "GLOBEPLUG"

#: Per-user files carried over from the old configuration directory.  The
#: service info (port + token) and the tray lock are runtime state, not
#: configuration, so they stay behind.
MIGRATED_CONFIG_FILES = ("devices.json", "schedules.json", "radio.json")

#: State files carried over from the old state directory.
MIGRATED_STATE_FILES = ("key", "state.json")

MIGRATION_MARKER = ".migrated-from-globeplug"

_migrated = False


def env(name: str, default: str | None = None) -> str | None:
    """Return ``PLUGBEACON_<name>``, falling back to ``GLOBEPLUG_<name>``.

    The new variable always wins, including when it is set to an empty string.
    """
    value = os.environ.get(f"{ENV_PREFIX}_{name}")
    if value is None:
        value = os.environ.get(f"{LEGACY_ENV_PREFIX}_{name}")
    return default if value is None else value


# --------------------------------------------------------------------- paths

def _base(kind: str, slug: str, app_name: str) -> str:
    if os.name == "nt":
        if kind == "config":
            root = os.environ.get("APPDATA") or os.path.expanduser("~")
        else:
            root = (os.environ.get("LOCALAPPDATA")
                    or os.environ.get("APPDATA")
                    or os.path.expanduser("~"))
        return os.path.join(root, app_name)
    if kind == "config":
        root = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser(
            "~/.config")
    else:
        root = os.environ.get("XDG_STATE_HOME") or os.path.expanduser(
            "~/.local/state")
    return os.path.join(root, slug)


def _new_base(kind: str) -> str:
    return _base(kind, APP_SLUG, APP_NAME)


def _old_base(kind: str) -> str:
    return _base(kind, LEGACY_APP_SLUG, LEGACY_APP_NAME)


def _migrate_once() -> None:
    if not _migrated:
        migrate_legacy_config()


def config_dir() -> str:
    """Directory holding devices, schedules, and the radio choice."""
    _migrate_once()
    return _new_base("config")


def state_dir() -> str:
    """Directory holding the service log and legacy single-device state."""
    _migrate_once()
    return _new_base("state")


def legacy_config_dir() -> str:
    """The old GlobePlug configuration directory, if it still exists."""
    return _old_base("config")


def legacy_state_dir() -> str:
    """The old GlobePlug state directory, if it still exists."""
    return _old_base("state")


def config_path(name: str) -> str:
    return os.path.join(config_dir(), name)


def state_path(name: str) -> str:
    return os.path.join(state_dir(), name)


# ----------------------------------------------------------------- migration

def _private(path: str) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _copy_missing(source_dir: str, target_dir: str,
                  names: tuple[str, ...]) -> tuple[list[str], list[str]]:
    """Copy files that exist in *source_dir* but not in *target_dir*."""
    copied: list[str] = []
    problems: list[str] = []
    os.makedirs(target_dir, exist_ok=True)
    for name in names:
        source = os.path.join(source_dir, name)
        target = os.path.join(target_dir, name)
        if not os.path.isfile(source) or os.path.exists(target):
            continue
        try:
            shutil.copy2(source, target)
            _private(target)
            copied.append(name)
        except OSError as exc:
            problems.append(f"{name}: {exc}")
    return copied, problems


def _write_marker(path: str, lines: list[str]) -> None:
    temporary = path + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(f"# PlugBeacon migration from {LEGACY_APP_NAME}\n")
            handle.write(f"# {time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
            for line in lines:
                handle.write(line + "\n")
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def migrate_legacy_config(force: bool = False) -> dict:
    """Copy an old ``globeplug`` configuration to the new location once.

    Returns a small report: ``{"config": [...], "state": [...],
    "skipped": bool, "problems": [...]}``.  Missing old directories are not an
    error; the marker is then written so later runs stay cheap.
    """
    global _migrated
    report = {"config": [], "state": [], "skipped": False, "problems": []}
    if _migrated and not force:
        report["skipped"] = True
        return report
    _migrated = True

    if env("NO_MIGRATE"):
        report["skipped"] = True
        return report

    new_config = _new_base("config")
    old_config = _old_base("config")
    marker = os.path.join(new_config, MIGRATION_MARKER)

    if os.path.exists(marker) and not force:
        report["skipped"] = True
        return report

    if not os.path.isdir(old_config):
        return report

    try:
        copied, problems = _copy_missing(
            old_config, new_config, MIGRATED_CONFIG_FILES)
    except OSError as exc:
        _migrated = False
        report["problems"].append(str(exc))
        return report
    report["config"] = copied
    report["problems"].extend(problems)

    old_state = _old_base("state")
    if os.path.isdir(old_state):
        try:
            copied, problems = _copy_missing(
                old_state, _new_base("state"), MIGRATED_STATE_FILES)
            report["state"] = copied
            report["problems"].extend(problems)
        except OSError as exc:
            report["problems"].append(str(exc))

    if not report["problems"]:
        notes = [f"copied config/{name}" for name in report["config"]]
        notes += [f"copied state/{name}" for name in report["state"]]
        _write_marker(marker, notes)
    else:
        # Try again next launch; a partial copy is harmless because existing
        # files are never overwritten.
        _migrated = False
    return report
