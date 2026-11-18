"""Shared ON/OFF command planning for the GUI, service, and CLI.

Every send needs freshly reserved sequence numbers so the plug's duplicate
filter does not drop repeated frames.  Keeping the frame planning here means
the GUI, the local service, and the headless CLI all behave identically.
"""
from __future__ import annotations

import threading

from plugbeacon.beacon import encode
from plugbeacon.devices import SN_MASK
from plugbeacon.transport import TARGET, TransportError

DP_ONOFF = 0x01
DP_BOOL = 0x01
DP_LEN = 0x01


def target_macs(store, targets) -> list[str]:
    """Expand ``["*"]`` to every saved MAC, or keep the explicit list."""
    if not targets or "*" in targets:
        return list(store.devices)
    return [mac for mac in targets if store.get(mac) is not None]


def plan_switch(store, macs, value: int, repeats: int):
    """Return ``[(device, [frame, ...]), ...]`` and reserve sequences."""
    if value not in (0, 1):
        raise ValueError("value must be 0 or 1")
    if not 1 <= int(repeats) <= 12:
        raise ValueError("repeats must be between 1 and 12")
    plans = []
    for mac in macs:
        if store.get(mac) is None:
            continue
        params = bytes([DP_ONOFF, DP_BOOL, DP_LEN, int(value)])
        base = store.reserve_sequence(mac, repeats)
        # reserve_sequence reloads the registry under a lock, so re-read the
        # device to use the freshest key if an import raced with this send.
        device = store.get(mac)
        if device is None:
            continue
        frames = [
            encode(TARGET, 7, (base + index) & SN_MASK, params, device.key)
            for index in range(repeats)
        ]
        plans.append((device, frames))
    return plans


def send_switch(transport, store, macs, value: int, repeats: int = 6,
                hold: float = 0.4, send_lock=None):
    """Send an ON/OFF command to several devices with interleaved rounds."""
    plans = plan_switch(store, macs, value, repeats)
    if not plans:
        raise TransportError("no matching saved devices")
    lock = send_lock or threading.Lock()
    with lock:
        for index in range(repeats):
            for _device, frames in plans:
                transport.send(frames[index], hold=hold)
    return plans
