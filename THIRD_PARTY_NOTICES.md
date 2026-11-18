# Third-party notices

PlugBeacon is MIT-licensed; see [`LICENSE`](LICENSE). The optional Bluetooth
Mesh support vendors MIT-licensed code and has additional runtime
dependencies.

## Vendored Bluetooth Mesh code

### btmesh 0.11.0 and the phase-0 provisioning harness

- Copyright (c) 2026 David Simon
- Upstream: <https://github.com/dasimon135/ha-bluetooth-mesh>
- Licence: MIT
- Location: `plugbeacon/mesh/btmesh/` and `plugbeacon/mesh/provisioning.py`
- Licence text: [`plugbeacon/mesh/LICENSE-btmesh`](plugbeacon/mesh/LICENSE-btmesh)

The vendored files keep their upstream MIT notice. PlugBeacon changes their
imports to live under `plugbeacon.mesh` and wraps them in a service-owned
session; the mesh protocol code itself is unchanged.

### LEDVANCE mesh adapter layer

- Copyright (c) 2026 Mimit3k
- Licence: MIT
- Location: `plugbeacon/mesh/core.py`

This is the MIT-licensed state, control, backup, and restore layer adapted
from the same project, with its default state path moved to
`~/.config/plugbeacon/mesh.json` (or `%APPDATA%\PlugBeacon\mesh.json`) and
its diagnostic naming adjusted for PlugBeacon.

The PyQt6 GUI from that project is **not** copied. PyQt6 is GPL-3.0 or
commercial, while PlugBeacon is MIT; the new Bulbs window is written with
Tkinter.

## Optional runtime dependencies

| Package | Licence | Used by |
| --- | --- | --- |
| `cryptography` | Apache-2.0 OR BSD-3-Clause | Mesh AES-CMAC/AES-CCM and key derivation |
| `bleak` | MIT | Mesh GATT proxy transport (BlueZ on Linux, WinRT on Windows) |
| `bleak-retry-connector` | MIT | Mesh connection retries |

These packages are only needed for mesh bulbs. Tuya plug control does not
use them. See `requirements-mesh.txt`.

## Tuya Beacon codec

The Tuya Beacon codec contains code derived from Tuya's MIT-licensed SDK.
Its notice is kept in
[`plugbeacon/LICENSE-Tuya`](plugbeacon/LICENSE-Tuya).
