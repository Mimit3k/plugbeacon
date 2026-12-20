"""Headless control and service/schedule management for PlugBeacon.

Examples::

    plugbeacon-ctl on                       # all saved plugs, via the service
    plugbeacon-ctl off DC:23:4F:4E:BF:05    # one plug
    plugbeacon-ctl on --local               # ignore the service
    plugbeacon-ctl status
    plugbeacon-ctl devices
    plugbeacon-ctl service start|stop|restart|status|log
    plugbeacon-ctl schedule add --name Morning --action on --time 07:00 \
        --days weekdays --target all
    plugbeacon-ctl schedule add --kind mesh --action level --value 20 \
        --time 20:00 --target 0x0002
    plugbeacon-ctl schedule list
    plugbeacon-ctl mesh list
    plugbeacon-ctl mesh add --name "Bulb 2"
    plugbeacon-ctl mesh level 0x0002 20
    plugbeacon-ctl scan --seconds 10

ON/OFF commands use the background service when it is running and fall back
to a direct radio send otherwise.  The service also runs the schedules; mesh
commands always require it because it owns the mesh keys and the radio.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from datetime import datetime

from plugbeacon.beacon import PAIR_KEY
from plugbeacon.commands import send_switch, target_macs
from plugbeacon.devices import DeviceStore, format_mac, normalize_mac
from plugbeacon.schedules import (
    Schedule,
    ScheduleStore,
    describe_targets,
    format_days,
    local_zone,
    parse_days,
    parse_unicast,
    stamp,
)
from plugbeacon.service_client import (
    ServiceError,
    ServiceManager,
    ServiceTransport,
    mesh_apply,
    mesh_devices,
    mesh_forget,
    mesh_provision,
    mesh_scan,
    mesh_status,
    request,
)


def _normalize_targets(values) -> list[str]:
    result = []
    for value in values or []:
        text = str(value).strip()
        if text in ("*", "all", "ALL"):
            return ["*"]
        result.append(normalize_mac(text))
    return result or ["*"]


def _normalize_mesh_targets(values) -> list[str]:
    result = []
    for value in values or []:
        text = str(value).strip()
        if text in ("*", "all", "ALL"):
            return ["*"]
        result.append(f"0x{parse_unicast(text):04x}")
    return result or ["*"]


def _print_json(payload) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _use_service(manager: ServiceManager, args) -> bool:
    if getattr(args, "local", False):
        return False
    running = manager.is_running()
    if getattr(args, "service", False) and not running:
        raise ServiceError("--service was given but the service is not running")
    return running


def _switch_service(manager: ServiceManager, macs, value: int,
                    repeats: int, hold: float) -> dict:
    info = manager.info()
    if info is None:
        raise ServiceError("the service is not running")
    if "*" in macs:
        timeout = 180.0
    else:
        timeout = max(30.0, 10.0 + repeats * (hold + 0.1) * len(macs))
    return request(info, "switch", timeout=timeout, targets=macs,
                   value=int(value), repeats=int(repeats), hold=float(hold))


def _switch_local(macs, value: int, repeats: int, hold: float) -> list:
    from plugbeacon.transport import get_transport

    store = DeviceStore()
    transport = get_transport()
    try:
        ok, message = transport.available()
        if not ok:
            raise ServiceError(message)
        if not getattr(transport, "can_send", True):
            raise ServiceError(message)
        targets = target_macs(store, macs)
        if not targets:
            raise ServiceError("no matching saved devices")
        return send_switch(transport, store, targets, value,
                           repeats=repeats, hold=hold)
    finally:
        try:
            if hasattr(transport, "close"):
                transport.close()
        except Exception:
            pass


def _do_switch(args, value: int) -> int:
    manager = ServiceManager()
    macs = _normalize_targets(args.targets)
    try:
        service = _use_service(manager, args)
        if service:
            result = _switch_service(manager, macs, value, args.repeats,
                                     args.hold)
            if args.json:
                _print_json(result)
            else:
                names = ", ".join(result.get("names") or result.get("macs") or [])
                print(f"sent {'ON' if value else 'OFF'} to {len(result['macs'])} "
                      f"device(s) via service: {names}")
        else:
            plans = _switch_local(macs, value, args.repeats, args.hold)
            devices = [device for device, _frames in plans]
            if args.json:
                _print_json({"macs": [d.mac for d in devices],
                             "names": [d.name for d in devices],
                             "value": value, "via": "local"})
            else:
                names = ", ".join(device.name for device in devices)
                print(f"sent {'ON' if value else 'OFF'} to {len(devices)} "
                      f"device(s) locally: {names}")
        return 0
    except (ServiceError, OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def command_status(args) -> int:
    manager = ServiceManager()
    info = manager.info()
    if info is None:
        if args.json:
            _print_json({"running": False})
        else:
            print("service: stopped")
        return 0
    status = manager.status()
    if args.json:
        _print_json(status)
        return 0 if status.get("running") else 1
    if not status.get("running"):
        print(f"service: not reachable ({status.get('error')})")
        return 1
    uptime = float(status.get("uptime") or 0)
    print(f"service: running (pid {status.get('pid')}, "
          f"{manager.endpoint(info)})")
    print(f"uptime:  {uptime / 60:.0f} min")
    print(f"radio:   {status.get('radio')} — "
          f"{'ready' if status.get('radio_ok') else 'unavailable'}")
    print(f"devices: {status.get('devices')}   "
          f"schedules: {len(status.get('schedules') or [])}")
    next_runs = [item for item in status.get("schedules") or []
                 if item.get("enabled") and item.get("next")]
    next_runs.sort(key=lambda item: datetime.fromisoformat(item["next"]))
    if next_runs:
        item = next_runs[0]
        action = item.get("action_text") or item["action"]
        print(f"next:    {stamp(datetime.fromisoformat(item['next']))} — "
              f"{item['name']} ({action}, {item['targets_text']})")
    else:
        print("next:    —")
    last = status.get("last_sent")
    if last:
        print(f"last:    {'ON' if last['value'] else 'OFF'} to "
              f"{len(last['macs'])} device(s) at "
              f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(last['time']))}")
    if status.get("last_error"):
        print(f"error:   {status['last_error']}")
    return 0


def command_devices(args) -> int:
    store = DeviceStore()
    rows = []
    for device in sorted(store.devices.values(), key=lambda d: d.name.lower()):
        rows.append({
            "mac": device.mac,
            "display_mac": device.display_mac,
            "name": device.name,
            "sequence": device.sequence,
            "key": device.key.hex(),
            "strategy": "personalised" if device.key != PAIR_KEY else "factory",
        })
    if args.json:
        _print_json(rows)
        return 0
    if not rows:
        print("no saved devices")
        return 0
    width = max(len(row["name"]) for row in rows)
    for row in rows:
        print(f"{row['display_mac']}  {row['name']:<{width}}  "
              f"sn={row['sequence']:>8}  key={row['key'][:8]}…  "
              f"{row['strategy']}")
    return 0


def command_service(args) -> int:
    manager = ServiceManager()
    action = args.service_command
    try:
        if action == "start":
            info = manager.start(wait=15.0)
            if args.json:
                _print_json(info)
            else:
                print(f"service started (pid {info['pid']}) at "
                      f"{manager.endpoint(info)}")
            return 0
        if action == "stop":
            stopped = manager.stop()
            if args.json:
                _print_json({"stopped": stopped})
            else:
                print("service stopped" if stopped else "service was not running")
            return 0
        if action == "restart":
            info = manager.restart(wait=15.0)
            if args.json:
                _print_json(info)
            else:
                print(f"service restarted (pid {info['pid']}) at "
                      f"{manager.endpoint(info)}")
            return 0
        if action == "log":
            text = manager.tail_log(args.lines)
            if text:
                print(text)
            else:
                print(f"(no log at {manager.log_path})")
            return 0
        return command_status(args)
    except ServiceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _schedule_rows(store: ScheduleStore):
    now = datetime.now(local_zone())
    rows = []
    for schedule in store.all():
        candidate = schedule.next_after(now)
        item = schedule.to_json()
        item["days_text"] = format_days(schedule.days)
        item["targets_text"] = describe_targets(schedule.targets)
        item["action_text"] = schedule.describe_action()
        item["next"] = candidate.isoformat() if candidate else None
        rows.append(item)
    return rows


def command_schedule(args) -> int:
    store = ScheduleStore()
    action = args.schedule_command
    if action == "add":
        try:
            kind = str(getattr(args, "kind", "plug") or "plug").lower()
            action_value = args.action.lower()
            if kind == "mesh":
                targets = _normalize_mesh_targets(args.target)
            else:
                if action_value not in ("on", "off"):
                    raise ValueError("plug schedules support on or off")
                targets = _normalize_targets(args.target)
            days = parse_days(args.days)
            label = {
                "on": "On", "off": "Off", "level": "Brightness",
                "temperature": "Colour temperature", "colour": "Colour",
            }.get(action_value, action_value.capitalize())
            schedule = Schedule(
                name=args.name or f"{label} at {args.time}",
                kind=kind,
                action=action_value,
                value=args.value,
                at=args.time,
                days=days,
                targets=targets,
                repeats=args.repeats,
                hold=args.hold,
                grace_minutes=args.grace,
                enabled=not args.disabled,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        store.upsert(schedule)
        if args.json:
            _print_json(schedule.to_json())
        else:
            print(f"added {schedule.id}: {schedule.name} — "
                  f"{schedule.describe_action()} "
                  f"at {schedule.at} ({format_days(schedule.days)}, "
                  f"{describe_targets(schedule.targets)})")
            print("the service reloads schedules automatically"
                  if ServiceManager().is_running() else
                  "start the service to run schedules")
        return 0

    if action in ("list", "next"):
        rows = _schedule_rows(store)
        if action == "next":
            rows = [row for row in rows if row["enabled"] and row["next"]]
            rows.sort(key=lambda row: datetime.fromisoformat(row["next"]))
        if args.json:
            _print_json(rows)
            return 0
        if not rows:
            print("no schedules")
            return 0
        if action == "next":
            for row in rows[:10]:
                print(f"{stamp(datetime.fromisoformat(row['next']))}  "
                      f"{row['name']} — {row['action_text']} "
                      f"({row['targets_text']})")
            return 0
        for row in rows:
            state = "on " if row["enabled"] else "off"
            nxt = stamp(datetime.fromisoformat(row["next"])) if row["next"] else "—"
            print(f"{row['id']}  [{state}] {row['kind']:<4} "
                  f"{row['action_text']:<10} "
                  f"{row['time']}  {row['days_text']:<24} "
                  f"{row['targets_text']:<14} next {nxt}  {row['name']}")
        return 0

    if action == "run":
        schedule = store.get(args.id)
        if schedule is None:
            print(f"error: no schedule with id {args.id}", file=sys.stderr)
            return 1
        manager = ServiceManager()
        try:
            if schedule.kind == "mesh":
                if not _use_service(manager, args):
                    raise ServiceError(
                        "mesh schedules need the background service")
                info = manager.info()
                if info is None:
                    raise ServiceError("the service is not running")
                action, value = schedule.scheduled_action()
                result = mesh_apply(info, schedule.targets, action, value)
                print(f"ran “{schedule.name}” via service: "
                      f"{result.get('applied', 0)} bulb(s)")
                for item in result.get("results") or []:
                    if not item.get("ok"):
                        print(f"  {item.get('name')}: {item.get('error')}",
                              file=sys.stderr)
                return 0
            if _use_service(manager, args):
                result = _switch_service(manager, schedule.targets,
                                         schedule.plug_value,
                                         schedule.repeats, schedule.hold)
                print(f"ran “{schedule.name}” via service: "
                      f"{len(result['macs'])} device(s)")
            else:
                plans = _switch_local(schedule.targets, schedule.plug_value,
                                      schedule.repeats, schedule.hold)
                print(f"ran “{schedule.name}” locally: "
                      f"{len(plans)} device(s)")
            return 0
        except (ServiceError, OSError, RuntimeError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    if action in ("enable", "disable", "remove"):
        if action == "remove":
            ok = store.remove(args.id)
        else:
            ok = store.set_enabled(args.id, action == "enable")
        if not ok:
            print(f"error: no schedule with id {args.id}", file=sys.stderr)
            return 1
        print(f"{action}d schedule {args.id}" if action != "disable"
              else f"disabled schedule {args.id}")
        return 0

    print(f"unknown schedule action: {action}", file=sys.stderr)
    return 2


def command_scan(args) -> int:
    manager = ServiceManager()
    store = DeviceStore()
    deadline = time.time() + max(1.0, args.seconds)
    printed = {}
    result = []
    info = manager.info()
    service_ok = bool(info) and manager.ping(info, timeout=1.0)[0]

    def report(advert) -> None:
        now = time.time()
        last = printed.get(advert.mac)
        if last is not None and last[0] == advert.status and now - last[1] < 2.0:
            return
        printed[advert.mac] = (advert.status, now)
        device = store.get(advert.mac)
        name = device.name if device else ""
        label = {0x01: "pairing", 0x04: "ready"}.get(
            advert.status, f"0x{advert.status:02x}")
        result.append({"mac": advert.mac, "status": advert.status,
                       "rssi": advert.rssi, "name": name})
        if not args.json:
            print(f"{format_mac(advert.mac)}  {label:<9} {advert.rssi:>4} dBm  "
                  f"{name}")

    if service_ok:
        transport = ServiceTransport(manager=manager, info=info)
        stop = threading.Event()
        thread = threading.Thread(target=transport.scan, args=(report, stop),
                                  daemon=True)
        thread.start()
        try:
            while time.time() < deadline:
                time.sleep(0.1)
        finally:
            stop.set()
            transport.close()
            thread.join(2.0)
    else:
        from plugbeacon.transport import get_transport

        transport = get_transport()
        ok, message = transport.available()
        if not ok:
            print(f"error: {message}", file=sys.stderr)
            return 1
        stop = threading.Event()
        thread = threading.Thread(target=lambda: transport.scan(report, stop),
                                  daemon=True)
        thread.start()
        try:
            while time.time() < deadline:
                time.sleep(0.1)
        finally:
            stop.set()
            thread.join(2.0)
            if hasattr(transport, "close"):
                transport.close()
    if args.json:
        _print_json(result)
    return 0


def _mesh_service() -> tuple[ServiceManager, dict]:
    manager = ServiceManager()
    info = manager.info()
    if info is None or not manager.ping(info, timeout=1.5)[0]:
        raise ServiceError(
            "the background service is not running; start it with "
            "./plugbeacon-ctl service start or open PlugBeacon")
    return manager, info


def _format_bulb(device: dict) -> str:
    unicast = int(device.get("unicast") or 0)
    bits = [f"0x{unicast:04x}", str(device.get("name") or "Bulb")]
    models = device.get("models") or []
    if models:
        bits.append(f"{len(models)} model(s)")
    if device.get("temperature"):
        bits.append(f"{int(device['temperature'])} K")
    if device.get("mode"):
        bits.append(str(device["mode"]))
    return "  ".join(bits)


def command_mesh(args) -> int:
    action = args.mesh_command
    try:
        _manager, info = _mesh_service()
        if action == "list":
            reply = mesh_devices(info)
            if args.json:
                _print_json(reply)
                return 0
            devices = reply.get("devices") or []
            if not devices:
                print("no mesh bulbs; add one with: plugbeacon-ctl mesh add")
                return 0
            for device in devices:
                print(_format_bulb(device))
            mesh = reply.get("mesh") or {}
            if mesh.get("path"):
                print(f"keys: {mesh['path']}")
            return 0

        if action == "scan":
            reply = mesh_scan(info, args.seconds)
            if args.json:
                _print_json(reply)
                return 0
            found = reply.get("unprovisioned") or []
            if not found:
                print("no unprovisioned bulbs found")
            for item in found:
                print(f"unprovisioned {item.get('address')}  "
                      f"uuid {item.get('uuid')}  "
                      f"name {item.get('name') or '—'}")
            proxies = reply.get("proxies") or []
            for item in proxies:
                print(f"proxy {item.get('address')}  "
                      f"{item.get('identification')}  "
                      f"{'ours' if item.get('ours') else ''}".rstrip())
            return 0

        if action == "add":
            reply = mesh_provision(info, args.name, args.uuid or None)
            if args.json:
                _print_json(reply)
                return 0
            unicast = int(reply.get("unicast") or 0)
            print(f"added {reply.get('name') or args.name} at 0x{unicast:04x} "
                  f"({len(reply.get('bound_models') or [])} model(s) bound)")
            return 0

        if action == "status":
            reply = mesh_status(info, args.unicast)
            if args.json:
                _print_json(reply)
                return 0
            bits = [reply.get("name") or "Bulb"]
            if reply.get("on") is True:
                bits.append("on")
            elif reply.get("on") is False:
                bits.append("off")
            if reply.get("level_pct") is not None:
                bits.append(f"{int(reply['level_pct'])}%")
            if reply.get("temperature"):
                bits.append(f"{int(reply['temperature'])} K")
            print("  ".join(str(bit) for bit in bits))
            return 0

        if action == "forget":
            reply = mesh_forget(info, args.unicast)
            print(f"removed {reply.get('name') or args.unicast} from this "
                  "computer's mesh list (the bulb itself is unchanged)")
            return 0

        value = None
        if action == "level":
            value = args.value
        elif action == "temperature":
            value = args.value
        elif action == "colour":
            value = args.value
        reply = mesh_apply(info, [args.unicast], action, value)
        if args.json:
            _print_json(reply)
            return 0
        results = reply.get("results") or []
        if results and not results[0].get("ok"):
            raise ServiceError(results[0].get("error") or "the bulb failed")
        print(f"{action} sent to {args.unicast}: "
              f"{reply.get('applied', 0)} bulb(s)")
        return 0
    except (ServiceError, OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="plugbeacon-ctl",
        description="Control PlugBeacon devices, the service, and schedules")
    parser.add_argument("--json", action="store_true",
                        help="print machine-readable JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    for name, value in (("on", 1), ("off", 0)):
        switch = sub.add_parser(name, help=f"switch saved plugs {name.upper()}")
        switch.add_argument("targets", nargs="*", metavar="MAC",
                            help="MAC addresses (default: all saved plugs)")
        switch.add_argument("--repeats", type=int, default=6,
                            help="frames per device (default 6)")
        switch.add_argument("--hold", type=float, default=0.4,
                            help="advertise time per frame (default 0.4s)")
        mode = switch.add_mutually_exclusive_group()
        mode.add_argument("--local", action="store_true",
                          help="send directly instead of using the service")
        mode.add_argument("--service", action="store_true",
                          help="require the service (fail if it is stopped)")
        switch.set_defaults(func=lambda args, value=value: _do_switch(args, value))

    status = sub.add_parser("status", help="show the service and schedule state")
    status.set_defaults(func=command_status)

    devices = sub.add_parser("devices", help="list saved devices and sequences")
    devices.set_defaults(func=command_devices)

    service = sub.add_parser("service", help="manage the background service")
    service_sub = service.add_subparsers(dest="service_command")
    for name in ("start", "stop", "restart", "status"):
        item = service_sub.add_parser(name)
        item.set_defaults(func=command_service)
    log = service_sub.add_parser("log", help="show the service log")
    log.add_argument("--lines", type=int, default=80)
    log.set_defaults(func=command_service)
    service.set_defaults(service_command="status", func=command_service)

    schedule = sub.add_parser("schedule", help="manage weekly schedules")
    schedule_sub = schedule.add_subparsers(dest="schedule_command",
                                           required=True)
    listing = schedule_sub.add_parser("list", help="list all schedules")
    listing.set_defaults(func=command_schedule)
    upcoming = schedule_sub.add_parser("next", help="show upcoming runs")
    upcoming.set_defaults(func=command_schedule)

    add = schedule_sub.add_parser("add", help="add a weekly schedule")
    add.add_argument("--name", default="")
    add.add_argument("--kind", choices=("plug", "mesh"), default="plug",
                     help="what the schedule controls (default: plug)")
    add.add_argument("--action", required=True,
                     choices=("on", "off", "level", "temperature", "colour"),
                     help="plug: on/off; mesh: on/off/level/temperature/colour")
    add.add_argument("--value", default=None,
                     help="mesh brightness 0..100, Kelvin 1000..10000, "
                          "or #rrggbb")
    add.add_argument("--time", required=True, metavar="HH:MM")
    add.add_argument("--days", default="daily",
                     help="daily, weekdays, weekends, or mon,tue,...")
    add.add_argument("--target", action="append", metavar="TARGET",
                     help="plug MAC or mesh address 0x0002; repeat for "
                          "several (default all)")
    add.add_argument("--repeats", type=int, default=6)
    add.add_argument("--hold", type=float, default=0.4)
    add.add_argument("--grace", type=int, default=30,
                     help="minutes a late run may still fire (default 30)")
    add.add_argument("--disabled", action="store_true")
    add.set_defaults(func=command_schedule)

    for name in ("enable", "disable", "remove", "run"):
        item = schedule_sub.add_parser(name)
        item.add_argument("id")
        if name == "run":
            mode = item.add_mutually_exclusive_group()
            mode.add_argument("--local", action="store_true")
            mode.add_argument("--service", action="store_true")
        item.set_defaults(func=command_schedule)

    mesh = sub.add_parser("mesh", help="control and provision mesh bulbs")
    mesh_sub = mesh.add_subparsers(dest="mesh_command", required=True)
    listing = mesh_sub.add_parser("list", help="list bulbs in the mesh")
    listing.set_defaults(func=command_mesh)
    scan = mesh_sub.add_parser("scan", help="find unprovisioned bulbs")
    scan.add_argument("--seconds", type=float, default=10.0)
    scan.set_defaults(func=command_mesh)
    add_bulb = mesh_sub.add_parser("add", help="provision a factory-reset bulb")
    add_bulb.add_argument("--name", default="Bulb")
    add_bulb.add_argument("--uuid", default="",
                          help="Device UUID from the beacon (default: first)")
    add_bulb.set_defaults(func=command_mesh)
    status = mesh_sub.add_parser("status", help="read one bulb's status")
    status.add_argument("unicast")
    status.set_defaults(func=command_mesh)
    forget = mesh_sub.add_parser(
        "forget", help="remove a bulb from this computer's mesh list")
    forget.add_argument("unicast")
    forget.set_defaults(func=command_mesh)
    for name in ("on", "off"):
        item = mesh_sub.add_parser(name, help=f"switch a bulb {name.upper()}")
        item.add_argument("unicast")
        item.set_defaults(func=command_mesh)
    level = mesh_sub.add_parser("level", help="set brightness 0..100%%")
    level.add_argument("unicast")
    level.add_argument("value", type=int)
    level.set_defaults(func=command_mesh)
    temperature = mesh_sub.add_parser(
        "temperature", help="set colour temperature in Kelvin")
    temperature.add_argument("unicast")
    temperature.add_argument("value", type=int)
    temperature.set_defaults(func=command_mesh)
    colour = mesh_sub.add_parser("colour", help="set colour as #rrggbb")
    colour.add_argument("unicast")
    colour.add_argument("value")
    colour.set_defaults(func=command_mesh)

    scan = sub.add_parser("scan", help="print nearby adverts for a while")
    scan.add_argument("--seconds", type=float, default=10.0)
    scan.set_defaults(func=command_scan)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        return 130
    except (ServiceError, OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
