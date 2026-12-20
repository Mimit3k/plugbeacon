# PlugBeacon — local control for Tuya Beacon plugs and mesh bulbs

A small, fully local GUI (and a matching command-line tool) for **Tuya
Beacon** smart plugs and **Bluetooth SIG Mesh** bulbs. It talks to plugs
directly over BLE advertising and to mesh bulbs through a local mesh
controller — no vendor app, account, or cloud service is involved. The plug
protocol was reverse-engineered and tested with the Globe GE50839; other
plugs that use the same broadcast frame should work as well.

The GUI can:

- keep one live list of saved Tuya plugs and Bluetooth Mesh bulbs, with
  their radio state and last command;
- switch selected devices on/off, or all of them at once;
- provision a brand-new (or reset) Tuya plug or mesh bulb;
- export plug keys and mesh backups, and import them on another computer;
- open a separate **Bulb controls** panel for brightness, colour
  temperature, colour, and status;
- use a Bluetooth adapter on Linux, a dedicated USB dongle on Windows
  (standalone), or a **Linux radio bridge**;
- run weekly plug and bulb schedules in a background service, including
  combined bulb brightness, colour temperature, and colour settings, with
  start/stop/restart controls in the GUI and a headless `plugbeacon-ctl`
  command;
- optionally provision and control Bluetooth SIG Mesh bulbs from the
  **Bulb controls** panel, including weekly mesh schedules;
- monitor and clear failed scheduled actions for both plugs and bulbs from
  **Schedules… → Pending retries…** (also available in **Bulb controls…**);
  see [Bluetooth Mesh bulbs](#bluetooth-mesh-bulbs);
- optionally serve a phone-friendly page from the background service for
  plugs, bulbs, schedules, and retries; see
  [Control plugs and bulbs from a phone](#control-plugs-and-bulbs-from-a-phone).

```
┌ PlugBeacon ────────────────────────────────────────────────────────────┐
│ PlugBeacon                          Linux (BlueZ) — scanning           │
│ [On selected] [Off selected] │ [All on] [All off] │ [Add device…]     │
│ [Rename] [Forget] │ [Export…] [Import…] │ [Bulb controls…] [Schedules…]│
│ Name │ Type │ Address │ State │ RSSI │ Last seen │ Key │ Last command │
│ Desk plug │ Plug │ DC:23:4F:4E:BF:05 │ ready │ -45 dBm │ now │ … │ on │
│ Bulb 1 │ Bulb │ 0x0002 │ On 100% │ │ │ mesh │ on                    │
│ Activity: …                                                            │
└────────────────────────────────────────────────────────────────────────┘
```

## Install

### Linux (recommended)

1. Clone the project:

   ```sh
   git clone git@github.com:Mimit3k/plugbeacon.git
   cd plugbeacon
   ```

2. Run the setup script:

   ```sh
   ./plugbeacon-setup            # follow the prompts; mesh is optional
   ./plugbeacon-setup --mesh     # include Bluetooth Mesh bulbs
   ./plugbeacon-setup --no-mesh  # plugs only
   ```

   The script installs missing OS packages, builds and installs
   `beacon-send`, and checks BlueZ, D-Bus, the adapter, and the display.
   It asks before using `sudo` and never transmits a radio frame.

3. Start the GUI:

   ```sh
   ./plugbeacon-gui
   ```

Already running GlobePlug? Your keys and schedules are migrated
automatically; see [Renamed from GlobePlug](#renamed-from-globeplug).

The first launch creates `~/.config/plugbeacon/devices.json` (or migrates
the old CLI key). Use **Add device…** for a new plug or mesh bulb, or
**Import…** to load keys or a mesh backup from another computer.

Useful options: `--check` reports problems without changing anything,
`--run` launches the GUI after setup, and `--yes` accepts the script's
prompts (mesh stays skipped unless you also pass `--mesh`; `sudo` may still
ask for your password). Run `./plugbeacon-setup --help` for the full list.

#### Manual Linux install

PlugBeacon needs Python 3.9 or newer. Install it if necessary, then install
the GUI prerequisites with your distribution's package manager:

| Distribution | Packages |
| --- | --- |
| Debian / Ubuntu / Mint / Pop!_OS | `python3-tk python3-dbus python3-gi bluez` |
| Fedora | `python3-tkinter python3-dbus bluez` |
| Arch / Manjaro | `tk python-dbus bluez bluez-utils` |
| openSUSE | `python3-tk python3-dbus bluez` |

Tkinter is provided by the OS and **cannot** be installed with `pip`. If
you use a virtual environment, create it with
`python3 -m venv --system-site-packages` so it can see the system Tkinter,
or run the GUI with the system `python3`.

Install the transmitter helper:

```sh
cd native
cc -O2 -Wall -Wextra -o beacon-send beacon-send.c
sudo install -o root -g root -m 0755 beacon-send /usr/local/bin/
sudo setcap cap_net_raw,cap_net_admin+ep /usr/local/bin/beacon-send
```

`beacon-send` is required for sending; scanning works without it. BlueZ's
normal advertising API cannot broadcast the exact Tuya frame, so the helper
sends it through raw HCI.

The system-tray icon is optional. On Debian/Ubuntu install it with
`sudo apt install python3-pystray`. Without it the GUI works normally, but
closing the window quits the app.

You need a working BLE adapter (usually `hci0`) and a running `bluetoothd`.
`bluetoothctl show` should report `Powered: yes`.

### Windows

Windows' built-in Bluetooth stack cannot transmit Tuya Beacon frames. Use
one of these:

- **Standalone (recommended):** a dedicated USB Bluetooth dongle bound to
  WinUSB. Install Python 3 from <https://www.python.org/downloads/windows/>,
  run `pip install -r requirements-windows.txt`, start
  `plugbeacon-gui.cmd`, then choose the dongle in **Radio…**. See
  [Windows (standalone)](#windows-standalone-a-dedicated-usb-bluetooth-dongle)
  for the Zadig steps.
- **Linux radio bridge:** run the GUI on Windows and let a Bluetooth-equipped
  Linux machine do the radio work. See
  [Linux radio bridge](#windows-alternative-linux-radio-bridge).

With neither option, Windows falls back to scan-only mode: you can import
and export keys, but On/Off and Pair are disabled. Mesh bulb support is
described in [Bluetooth Mesh bulbs](#bluetooth-mesh-bulbs).

## Using the GUI

### The device table

Saved Tuya plugs and mesh bulbs share one list. Each row shows the name,
device type, address (MAC for a plug, unicast for a bulb), live state,
signal strength, when it was last seen, key information, and the last
command sent. A bulb's state comes from its last status reply or the last
command sent from this window; stale bulb rows are greyed out while the
background service is unavailable.

Plug state meanings:

| State | Meaning |
| --- | --- |
| `ready` | normal operation (advertised status `0x04`) |
| `pairing` | the plug is in its pairing window (status `0x01`, LED blinking) |
| `not seen` | no advertisement within the stale timeout |
| `status 0x..` | an unexpected firmware state |

The relay on/off state is **not** advertised by this plug, so the table
cannot show whether it is currently on or off; the *Last command* column
shows the last command this app sent.

### Switching plugs and bulbs

- Select one or more rows (Ctrl/Shift-click) and press **On selected** or
  **Off selected**.
- **All on** / **All off** targets every plug and every mesh bulb. Bulbs
  are skipped with a log message if the background service is not running.
- Plug commands are sent as repeated broadcast frames. With several
  devices selected, the frame rounds are interleaved so each plug hears a
  command early instead of waiting for all frames of the previous plug.
- **Frames** (default 6) and **Hold** (default 0.4 s per frame) can be
  tuned for range/reliability. More frames and a longer hold improve the
  chance a plug receives the command.
- Bulb on/off goes through the service, which owns the mesh link. Brightness,
  colour temperature, and colour are configuration changes: they update the
  bulb without changing its on/off state. A brightness of `0 %` still turns
  the bulb off.

### Renaming and forgetting

Select a row and use **Rename** to change its display name. A bulb is renamed
in PlugBeacon's local mesh list only (no radio traffic), but the background
service must be running. **Forget** removes the device from this computer
and does **not** reset or change it: re-import a key file or mesh backup, or
pair/provision it again, to restore control.

### Pairing / provisioning a new device

**Add device…** always offers **Tuya plug…** and **Mesh bulb…**, regardless
of what is selected in the device list or which device types are already
saved. The plug pairing window hides plugs that are already in your list, so
the nearby-device list only shows candidates you can still add.

**Mesh bulb** is covered in [Adding a factory-reset bulb](#adding-a-factory-reset-bulb).
For a Tuya plug:

1. Put the plug into pairing mode: hold its power button for about
   5–10 seconds until the LED blinks. If that does nothing, switch it on
   for ~3 s, off for ~1 s, five times, then leave it on.
2. Select the blinking device in the list (or type its MAC address).
3. Give it a name and press **Provision**.

Provisioning replaces the public SDK key with a random 16-byte key and
stores it locally. The dialog waits for the plug's acknowledgement and
reports success or failure. After provisioning, only this computer (or a
computer you exported the key to) can control the plug.

**Save with factory key** registers a plug without changing its key. This
is useful for testing or for a plug you have not provisioned yet, but the
factory key is public, so any nearby Tuya Beacon sender could operate it.

If the app cannot transmit (for example the Windows WinRT fallback
without a raw-HCI dongle), **Provision** is disabled and the dialog explains
why.

### Exporting and importing devices

**Export…** adapts to the selected rows:

- one or more plugs write a `plugbeacon-keys` JSON file containing the MAC,
  name, key, and sequence number, plus an `exported` timestamp;
- one bulb writes a single-bulb mesh backup;
- several bulbs, or no selection while both types exist, write the whole
  mesh backup. A mixed plug/bulb selection offers a choice instead of
  guessing.

**Import…** reads the file's `format` field and routes it automatically:
`plugbeacon-keys` merges into the plug registry (existing devices are
updated, new ones added; a locally stored sequence number is kept if it is
further ahead), while `bulbctl-config` asks whether to merge into or replace
the current mesh. Plain JSON lists from older PlugBeacon versions still
import as plug keys.

Use this to move control to another computer: export on the original
machine, copy the file over a trusted channel, and import on the second
machine.

> **The export files contain secret keys.** Mesh backups and plug key files
> are written with mode `0600` on Linux, but treat them like password files:
> keep them private, delete them after importing, and never email or
> cloud-sync them.

To recover a plug whose key is lost: put it through the five power cycles
again, choose **Add device… → Tuya plug…**, and provision it with a fresh
key. The new key replaces the old one on the plug.

## Bluetooth Mesh bulbs

PlugBeacon can also control **Bluetooth SIG Mesh** lamps — the same class of
lamp as the LEDVANCE/Sylvania SMART+ mesh bulbs — fully locally, with no
vendor app, account, cloud, or hub. The mesh stack is vendored under
`plugbeacon/mesh/` and is MIT-licensed (see
[`plugbeacon/mesh/LICENSE-btmesh`](plugbeacon/mesh/LICENSE-btmesh)).

This release covers the whole local workflow:

- provision a factory-reset bulb into a new mesh, or import an existing one;
- list the bulbs in the mesh and show their status;
- switch a bulb on/off;
- set brightness, colour temperature, and RGB colour;
- create weekly schedules that set bulb brightness, colour temperature,
  colour, or power — for one bulb or all of them;
- export the whole mesh or one bulb to a private JSON backup;
- import a backup (merge, or replace the current mesh);
- change this computer's controller device address when several computers
  share the same bulbs.

Brightness, colour temperature, and colour can be changed while the lamp is
off; the new setting is stored and used the next time it is switched on.
Only the On/Off controls (or brightness `0 %`) change power, so a scheduled
“dim to 20 %” no longer lights a bulb that was dark.

The mesh keys live in `plugbeacon/mesh.json` (`0600` on Linux) and never
leave the computer unless you export a backup. Provisioning, control, and
schedules all run locally over Bluetooth; there is no cloud account, hub, or
vendor app.

### Requirements

Mesh support is optional and needs **Python 3.12 or newer**, `bleak`, and
`cryptography`; `bleak-retry-connector` is recommended. Tuya plugs work
without these packages.

The easiest install is:

```sh
./plugbeacon-setup --mesh
```

On Debian/Ubuntu this uses the distribution packages, so no virtual
environment is needed. Other systems, or missing packages, fall back to a
project `.venv` created with `--system-site-packages` and
`requirements-mesh.txt`. Use `--no-mesh` to skip the optional question.

Manual Debian/Ubuntu install:

```sh
sudo apt install python3-bleak python3-bleak-retry-connector \
    python3-cryptography python3-dbus python3-gi python3-tk bluez
./plugbeacon-gui
```

Virtual-environment fallback:

```sh
sudo apt install python3-venv python3-dbus python3-gi python3-tk bluez
python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install -r requirements-mesh.txt
./plugbeacon-gui
```

Keep `--system-site-packages`: the mesh worker needs `bleak` from the venv
and the system D-Bus/PyGObject bindings for normal BlueZ discovery. On
Windows, install `requirements-mesh.txt` into the Python that runs
PlugBeacon.

### Import the existing mesh state

If the standalone mesh project already has
`~/.config/bulbctl/state.json`, the first mesh operation copies its keys,
controller address, and bulb list to
`~/.config/plugbeacon/mesh.json`. The old project should then stay closed:
only one process may own the mesh state and sequence cursor. A one-time
message in the Bulb controls panel records the import.

If you prefer not to migrate automatically, set `PLUGBEACON_MESH_STATE` to
the desired new path, or `PLUGBEACON_MESH_LEGACY` to another old
`state.json`. `PLUGBEACON_MESH_STATE` also overrides the new mesh file for
testing.

### The Bulb controls panel

Select a bulb in the main list and choose **Bulb controls…** (double-clicking
the row also opens it). If the background service is not running, the panel
offers **Start service**; PlugBeacon releases its local radio first, then
attaches to the service. The service owns the mesh keys and the GATT proxy
connection, so the GUI never opens the mesh state or a second Bluetooth
session.

The panel lists each bulb with its unicast address and shows the last known
power, brightness, temperature, and colour, with controls for on/off,
brightness, colour temperature, and colour presets. Status is refreshed only
while the panel is visible. Closing it (or hiding PlugBeacon in the tray)
releases the proxy link so the adapter is idle again.

Add, rename, forget, import, and export bulbs from the main window; the
**Bulb controls** panel is only for day-to-day control.

**Pending retries…** lists every device waiting for a scheduled retry,
including Tuya plugs and mesh bulbs. Each row shows the device, its type, the
scheduled action, the rule that triggered it, the next attempt time (counted
down live), how many attempts have failed, and the last error. Open it from
**Schedules… → Pending retries…** (it relates to every device type) or from
this panel. Select a row and choose **Cancel selected**, or choose
**Cancel all** to drop the whole queue. Cancelling only removes the pending
actions; the schedules themselves are unchanged, so the next trigger runs
normally.

**Controller 0x…** changes the mesh unicast address this computer uses as
its source address — the controller device ID shown in mesh apps. Give each
computer a different address when they share the same bulbs (for example
`0x7fff` on the second one), and run only one controller at a time. Changing
it does **not** re-provision or reset any bulb: the service reconnects with
the new source address and advances its message counter for safety. The
address must be between `0x0001` and `0x7fff` and must not overlap a bulb's
unicast range.

### Adding a factory-reset bulb

Select a bulb row (or choose **Add device… → Mesh bulb…**) and start the
provisioning dialog. First put the lamp into its factory-reset / pairing
mode — for most bulbs that means switching it off and on five times, or
holding the remote's pair button until it pulses. A lamp that already
belongs to a mesh (including this one) must be reset first; otherwise it
does not advertise as unprovisioned.

Choose **Scan again**, select the bulb (it is listed with its address and
device UUID), give it a name, and choose **Add to mesh**. The computer
provisions the lamp with fresh mesh keys, then binds its control models.
This takes one to three minutes: keep the lamp powered and close to the
computer, and leave PlugBeacon (or the service) running. No cloud account,
hub, or vendor app is involved.

If the scan finds nothing, reset the lamp again and retry. If provisioning
fails, nothing is added; move the bulb closer and retry. **Forget** in the
main window only removes the bulb from this computer's list — the lamp keeps
its keys and can be restored from a backup.

### Mesh schedules

Mesh bulbs use the same weekly scheduler as plugs. Open **Schedules…**, and
either press **Add…** or select exactly one bulb in the main list first and
press **Schedules…** to target it directly. A schedule has:

- a time (`HH:MM`, 24-hour) and weekdays;
- a device type: **Tuya plug** or **Mesh bulb**;
- an action: on, off, brightness (`0`–`100 %`), colour temperature
  (`1000`–`10000 K`), or colour (`#rrggbb`);
- one or more bulbs, or **All mesh bulbs**.

The target list shows the devices of the chosen type. When both plugs and
bulbs exist, use **Show mesh bulbs** under the list (or the **Mesh bulb**
device type) to list them; **Show Tuya plugs** goes back.

For example, to lower the bulbs to 20 % at 20:00 every day:

```sh
./plugbeacon-ctl schedule add --kind mesh --action level --value 20 \
    --time 20:00 --days daily --target 0x0002
```

This changes the stored brightness without changing power, so add an `on`
step if you also want the rule to light a bulb that was off. Schedules are
stored in `schedules.json`; the service reloads the file automatically. A mesh run happens on a worker thread under the
radio lock, so the one-second scheduler tick is never blocked. The proxy
link is closed again when the run finishes; the next mesh operation
reconnects lazily. Bulbs that do not answer (for example, a lamp that is
powered off) are reported in the log and do not stop the rest of the list.

Each device that failed a scheduled action is retried once a minute from the
trigger, and keeps being retried once a minute until it succeeds. A newer
schedule trigger for the same device — from the same rule or another one —
replaces the pending retry and restarts the minute cadence; retries for
other devices are left alone. Tuya plugs do not acknowledge commands, so a
transport error (for example, the adapter being busy) is what queues their
retry; mesh bulbs are retried when they fail to answer. Retries run on their
own worker, use the same radio lock as normal sends, and release the mesh
proxy link after each attempt. Use **Schedules… → Pending retries…** (or
**Bulb controls… → Pending retries…**) to see the combined queue and cancel
pending actions if you no longer want them. If the service stops, the run
and its pending retries are dropped; the next service start begins afresh,
so a schedule missed while the service was down is covered only by its
`grace_minutes` window.

Mesh schedules, like all schedules, only fire while the background service
is running. Because the GUI-owned service stops when PlugBeacon quits, use
systemd (Linux) or Task Scheduler (Windows) to keep the service running for
unattended 20:00 dimming.

### Radio sharing and limits

On Linux, BlueZ discovery and an open mesh GATT proxy connection run at the
same time on the tested adapter, so the device table keeps updating while
the Bulb controls panel is open. Tuya commands are the exception: the tested
controller rejects raw-HCI advertising (`LE Set Advertising Enable`,
status `0x0c`) while a proxy connection exists. PlugBeacon handles this
automatically:

- before any Tuya `on`/`off` or raw send, the service closes the mesh proxy
  link;
- the Tuya frame is then transmitted normally;
- the next bulb status or control reconnects to the proxy (usually a few
  seconds; occasionally longer if the proxy advertisement is missed).

This keeps schedules and plug commands reliable; it means a bulb command can
briefly wait for a reconnect after a plug command, and the reverse never
fails.

On Windows, mesh uses the normal Windows Bluetooth stack through
`bleak`/WinRT. The standalone raw-HCI Tuya backend claims a dedicated USB
dongle through WinUSB, which that stack cannot share; use a second adapter
(or the Linux bridge) if you need both on one Windows computer.

## Controlling one plug from several computers

Yes — the plug accepts broadcast frames from any sender that holds its
device key. The computers do not need to know about each other.

Set up each extra computer the same way:

1. **Pair the plug once**, on one computer only. Provisioning it again
   from another computer replaces the plug's key and invalidates the
   first one.
2. On the first computer select the plug and click **Export…**; copy the
   key file over a trusted channel, then use **Import…** on the others.
3. Give every computer a way to transmit:

| Computer | Option |
| --- | --- |
| Linux | BlueZ adapter + `beacon-send` |
| Windows | Its own WinUSB dongle (**Radio… → Use a USB Bluetooth dongle**) |
| Windows without a dongle | A Linux radio bridge on the network |

Several computers can also share **one** Linux bridge; the bridge
serializes radio sends from all connected clients.

Confirm the keys match with `./plugbeacon-ctl devices` on each machine:
the plug's key fingerprint must be identical.

### What is shared, and what is not

- **Not shared:** the plug does not advertise its relay state, so each
  GUI shows only the commands *that* computer sent in its **Last
  command** column. A plug turned on from computer A still appears as
  `ready` (reachable), not “on”, on computer B.
- **Not shared:** schedules are stored per computer. If two machines
  have a 07:00 ON rule for the same plug, both will send it. Run
  schedules on one machine only if you want a single source of truth.
- **Partially shared:** sequence numbers are per registry and derived
  from the local clock. With NTP-synced clocks and the default six
  repeats, either computer can control the plug. Avoid sending
  contradictory ON and OFF commands at exactly the same moment: the
  plug's duplicate filter may drop one of the colliding frames.
- **Per machine:** only one process on a Windows computer can own a
  WinUSB dongle. Different computers with different dongles are fine.

Each machine runs its own localhost service and has its own
`service.json`; they do not coordinate with each other. After a lot of
use, optionally export from the busiest machine and re-import on the
others — import keeps the higher sequence number, which keeps the
counters close.

## Background service and schedules

The background service is one small daemon that:

- **owns the radio** (BlueZ, the raw-HCI USB dongle, or a bridge);
- runs the weekly plug and mesh-bulb schedules;
- serves the GUI and `plugbeacon-ctl` over a local JSON connection.

The GUI starts the service automatically when its tray icon starts and stops
it when PlugBeacon quits, so schedules run while PlugBeacon is open. To keep
schedules running at boot or while logged out, supervise the service with
systemd (Linux) or Task Scheduler (Windows) — PlugBeacon detects a systemd
unit and leaves that service running instead of stopping it on exit.

One process must own the radio. This matters most on Windows, where a
WinUSB dongle is exclusive: the GUI and a second scheduler process cannot
open it at the same time. The service solves that by making the GUI and the
headless command clients of one radio owner.

### Start it from the GUI

Click **Service…** in the top-right corner. The window shows:

- whether the service is running, its PID, uptime, and radio;
- the configured schedules and the next run;
- the last 20 lines of the service log;
- **Start**, **Stop**, **Restart**, and **Refresh** buttons.

When the GUI starts and its tray icon is available, it starts the service
automatically if none is running, then releases its local radio so the
daemon can own it. If a service is already running (for example under
systemd or `plugbeacon-ctl service start`), the GUI adopts it and does not
stop it on exit. Stop that service once (or use systemd) if you want
PlugBeacon to own the lifecycle from then on. **Quit PlugBeacon** stops
only a service that the GUI started. Set `PLUGBEACON_AUTO_SERVICE=0` to
keep the old manual behaviour.
Starting the service from the GUI first releases the GUI's local radio, so
the daemon can open the dongle. Stopping the service returns the GUI to the
local radio. Choosing a local radio in **Radio…** while the service is
running asks whether to stop the service first.

The GUI, the service, and `plugbeacon-ctl` share the same device registry and
schedules. After a service-side send, the GUI reloads the registry so its
sequence numbers stay current.

### Discovery runs on demand

The service does **not** scan at startup. Discovery starts when the first
client subscribes and stops when the last one disconnects:

- the GUI subscribes while its window is visible; closing it to the tray
  pauses discovery, and reopening resumes it;
- `./plugbeacon-ctl scan` subscribes for the duration of the scan;
- provisioning and mesh control briefly pause discovery so the mesh scan
  owns the adapter;
- `status`, `service`, `schedule`, `on`, and `off` do **not** subscribe.

This is safe for headless use: scheduled ON/OFF commands, scheduled mesh
commands, and `plugbeacon-ctl on/off` never needed discovery in the first
place. A machine with no GUI open can run schedules indefinitely without
keeping the Bluetooth adapter busy.

Cached advertisements are discarded when the last client leaves, so
reconnecting never shows stale "last seen" data.

Stopping discovery does not power the adapter down. After the last client
disconnects the controller can still show a solid LED because it remains
`Powered: yes`. Check the real state with:

```sh
bluetoothctl show
```

`Discovering: no` means PlugBeacon is no longer scanning; the light is just
the powered indicator. To turn Bluetooth off completely, use
`bluetoothctl power off` (that affects every application).

The separate `plugbeacon-bridge` is only a scanner for Windows hosts, so it
still scans continuously while it is running.

### Tray icon

When `pystray` is installed, the GUI adds an icon to the desktop's status
area: a white power-button ring wrapped around a Bluetooth rune, on a
rounded square. The square changes colour with the service:

| Colour | Meaning |
| --- | --- |
| Green | the background service is running |
| Grey | the background service is stopped |
| Amber | a start, stop, or restart is in progress |

**Click** the icon to open the window. **Right-click** it for:

- **Show PlugBeacon** — restore the window;
- **Start service**, **Stop service**, **Restart service** — the same
  operations as the **Service…** window. Starting the service from the
  tray first releases the GUI's local radio, exactly like the dialog;
- **Quit PlugBeacon** — stop scanning, close the radio, and exit the
  window and tray. It also stops the service that PlugBeacon started
  automatically. A service started by systemd or `plugbeacon-ctl` keeps
  running, because PlugBeacon is only a client of that one.

A primary click can only be seen by desktops that report it. Cinnamon uses
the AppIndicator backend, so the panel normally opens the menu when the icon
is clicked; choose **Show PlugBeacon** there. On a classic X11 tray without
AppIndicator support (and on Windows) the GTK status icon is used and one
click opens the window. Newer `libayatana-appindicator` versions report the
click directly; on older ones the menu is the fallback. Set
`PLUGBEACON_TRAY_BACKEND=gtk` or `PLUGBEACON_TRAY_BACKEND=appindicator` to
force a backend, or leave it at the default `auto`.

When the tray icon is active, closing the window with **X** hides it
instead of quitting: the service and the tray icon keep running. Hiding the
window also pauses Bluetooth discovery, and reopening it resumes discovery;
the tray by itself never scans. Click the tray icon (or choose
**Show PlugBeacon**) to bring the window back.
Use **Quit PlugBeacon** in the tray menu, the **Quit** button in the
window, or `Ctrl+Q` to exit the GUI and tray. Quitting also stops the
service that the GUI started, so nothing keeps running after the tray
closes. If the service was started externally (systemd or
`plugbeacon-ctl service start`), it is left alone; stop it with
`./plugbeacon-ctl service stop` or `systemctl --user stop plugbeacon`.
This hide-on-close behaviour is disabled when the tray cannot be created.

If your desktop does not show tray icons, start `plugbeacon-gui` again:
the new window appears even though the already-running instance keeps
the single tray icon.

Set `PLUGBEACON_TRAY=0` to disable the tray icon and restore the old
behaviour where **X** exits. Set `PLUGBEACON_AUTO_SERVICE=0` to stop the
GUI from starting and stopping the service; then use **Service…** or
`plugbeacon-ctl` as before.

The GUI and the standalone tray share a single-instance lock, so only one
icon is shown. To run a tray without the main window:

```sh
./plugbeacon-tray
```

It shows the same menu; **Show PlugBeacon** starts the GUI. Like the GUI's
tray, it starts the service automatically and stops it when the tray exits;
if a service is already running, it adopts that one instead. Run either the
GUI or `plugbeacon-tray`, not both: if the GUI is running, use its tray
icon.

On GNOME, tray icons require an AppIndicator/status-notifier extension
(for example *AppIndicator and KStatusNotifierItem Support*). KDE,
XFCE, Cinnamon, and most other desktops show them directly. On Windows
the icon may start in the notification-area overflow; drag it onto the
taskbar to keep it visible.

The backend is chosen automatically. Cinnamon uses the AppIndicator
backend because its XEmbed systray applet can drop the right-click menu's
pointer grab, so the menu sometimes closes as soon as the mouse button is
released. A classic X11 tray without AppIndicator support (and Windows)
uses the GTK status icon, where one click opens the window; other
AppIndicator/Wayland desktops use the normal pystray backend. Override it
with `PLUGBEACON_TRAY_BACKEND=gtk`, `PLUGBEACON_TRAY_BACKEND=appindicator`,
or `PLUGBEACON_TRAY_BACKEND=auto`. The GUI log prints
`Tray icon ready (<backend>)` so you can see which one is active.

### Edit schedules in the GUI

Click **Schedules…**. Each rule has:

| Field | Meaning |
| --- | --- |
| Name | label shown in the GUI and log |
| Device type | Tuya plug or mesh bulb; bulb actions are available after choosing **Mesh bulb** |
| Action | plugs: ON or OFF; bulbs: On or Off (deeper settings live under **Also set**) |
| Also set | bulbs only: optionally add brightness, colour temperature, and/or colour to the same run |
| Time | local wall-clock time, `HH:MM` (24-hour) |
| Days | any combination of Monday–Sunday, or All / Weekdays / Weekends |
| Targets | all saved plugs/bulbs, or selected ones |
| Frames / Hold | radio repeats and advertising time |
| Grace | how late a missed run may still fire (default 30 min) |
| Enabled | temporarily disable a rule without deleting it |

The dialogs write `schedules.json` atomically. The running service notices
the file change within about a second and reloads it; **you do not need to
restart the service** after adding or editing a rule.

A bulb rule can set more than one thing in the same run. Choose **On** or
**Off** under **Action**, then tick any combination of **Brightness**,
**Colour temperature**, and **Colour** under **Also set**. The service applies
the main action first, then the checked extras in that order, to each target
bulb. For example, one evening rule can turn the bulb on, dim to 20 %, set a
warm 2700 K, and then apply a colour — useful when you want a single schedule
entry instead of several rules firing at the same minute. A failed bulb is
retried with the whole combined action, not just its last step. Setting both
colour temperature and colour is allowed; the later colour step wins the
bulb's mode. Extras can also follow an **Off** action: they update the bulb's
stored brightness, temperature, or colour without turning it back on.

### Schedule semantics

- Times are local wall-clock times. The app uses the system time zone and
  `zoneinfo`, so daylight-saving transitions are handled on a best-effort
  basis.
- The service **does not catch up** runs that were missed while it was
  stopped or the computer was asleep. A run later than its grace window is
  logged as skipped instead of firing hours late.
- A scheduled send has no acknowledgement: the plug does not advertise its
  relay state. The log says “sent”, not “confirmed on”.
- Each scheduled send reserves fresh sequence numbers in the registry and
  serializes with GUI sends through one service send lock.

### Control it headlessly

```sh
./plugbeacon-ctl status                  # service, radio, next run, last send
./plugbeacon-ctl on                      # all saved plugs, via the service
./plugbeacon-ctl off DC:23:4F:4E:BF:05   # one plug
./plugbeacon-ctl on --local              # ignore the service, send directly
./plugbeacon-ctl service start
./plugbeacon-ctl service stop
./plugbeacon-ctl service restart
./plugbeacon-ctl service log --lines 40
./plugbeacon-ctl schedule list
./plugbeacon-ctl schedule next
./plugbeacon-ctl schedule add --name Morning --action on --time 07:00 \
    --days weekdays --target all
./plugbeacon-ctl schedule add --kind mesh --action level --value 20 \
    --time 20:00 --days daily --target 0x0002
./plugbeacon-ctl schedule disable <id>
./plugbeacon-ctl schedule run <id>       # send now, for testing
./plugbeacon-ctl mesh list               # bulbs in this mesh
./plugbeacon-ctl mesh scan               # unprovisioned bulbs nearby
./plugbeacon-ctl mesh add --name "Bulb 2"  # provision a reset bulb
./plugbeacon-ctl mesh status 0x0002
./plugbeacon-ctl mesh level 0x0002 20
./plugbeacon-ctl mesh temperature 0x0002 2700
./plugbeacon-ctl mesh colour 0x0002 '#ff8800'
./plugbeacon-ctl mesh on 0x0002
```

Mesh commands always go through the background service, because it owns
the mesh keys and the Bluetooth radio. With no service running they print a
message telling you to start it (`./plugbeacon-ctl service start`, or open
PlugBeacon). Run `./plugbeacon-ctl mesh list` first to see each bulb's
address.

`on`/`off` use the service when it is running and fall back to a direct
radio send when it is stopped. `--service` requires the service; `--local`
always sends directly. Neither subscribes to discovery, so these commands do
not turn the adapter's scanning on.

### Control plugs and bulbs from a phone

The background service can also serve a small web page for phones and
tablets on the same network. It runs inside the service process, not as a
second daemon, so it uses the same radio, device registry, schedules, and
retry queue as the desktop app. The page is only available while that
service runs; the GUI's local-radio mode does not open a listener.

Open **Service…**, tick **Enable the phone/tablet page**, and save. The
default port is `8780`, so the page is at `http://<computer-ip>:8780`.
**Open page** launches it locally, and the dialog shows the address to type
on the phone. Changing any of these web settings needs a service restart;
the dialog offers to do that.

A password is optional. **Require a password (recommended)** is ticked by
default; any non-empty password is accepted, with no minimum length. If you
turn it off and save, the page is served without a sign-in screen, so
anyone who can reach that port on your LAN can control your devices. The
dialog asks for confirmation before switching to open access and warns in
its details line while it runs that way. To remove an existing password,
open **Service…**, uncheck **Require a password**, and save; this also
invalidates sessions signed in with the old password. Open access is
intended only for a trusted home network — use a password whenever
untrusted devices can join it.

The page has three tabs:

- **Devices** — plugs (on/off) and mesh bulbs. Bulbs support on/off,
  brightness, colour temperature, RGB colour, and an explicit **Read
  status** that opens the Bluetooth link and fetches the current values.
  Otherwise the page shows the last known or persisted state; plugs have no
  read-back, so their badge reflects the last command sent.
- **Schedules** — create, edit, enable/disable, and delete the same weekly
  rules as the desktop dialog. Bulb rules use the same simple **On**/**Off**
  action, with brightness, colour temperature, and colour as optional **Also
  set** checkboxes. Changes are written to `schedules.json` and the running
  service picks them up immediately.
- **Retries** — pending scheduled retries for plugs and bulbs, with the next
  attempt time, attempt count, and last error; cancel one entry or the whole
  queue. The queue is in memory and is empty after a service restart.

The page refreshes every three seconds and pauses while the tab is hidden.
An idle Bluetooth mesh link is released after about 45 seconds without bulb
commands, so it does not block plug transmissions.

The listener is off by default. Settings live in
`~/.config/plugbeacon/web.json` (mode `0600`), which stores the port, an
optional scrypt password hash, and a session secret; the password itself is
never stored. Sessions last 30 days and are invalidated when the password
changes or is removed. When no password hash is present the page is open
and no sign-in is required. The existing JSON control socket stays on
`127.0.0.1:8766`; only this page listens on the LAN.

It is **plain HTTP**, not HTTPS. Use it only on a network you trust: anyone
who can capture traffic can read the password and the session cookie, and
without a password they need no credentials at all. Do not forward the port
from your router. For access from outside the house, use a VPN or an SSH
tunnel instead. Uncheck the box (or start the service with `--no-web`) when
you do not need the page.

On Windows, allow the Python or `plugbeacon-service` process through the
firewall for the chosen port on private networks. On Linux, open the port
in `ufw` or `firewalld` if you use a firewall. Some guest Wi-Fi networks
enable client isolation, which blocks phone-to-computer connections; use
the main network in that case.

### Supervise it with systemd (Linux)

A tray icon needs a graphical desktop session, so it cannot run at boot
without one. The background service can: it is a normal headless process and
does not need X, Wayland, or a logged-in desktop. Use a systemd unit when you
want schedules to run at boot, while logged out, or without opening
PlugBeacon. When PlugBeacon sees `plugbeacon.service` (user or system unit),
it does not start its own service and it does not stop the supervised one on
exit.

A **user** service is the simplest option. Create
`~/.config/systemd/user/plugbeacon.service` (`%h` is your home directory;
change both paths if the project lives elsewhere):

```ini
[Unit]
Description=PlugBeacon radio and schedule service
After=bluetooth.target

[Service]
Type=simple
WorkingDirectory=%h/plugbeacon
ExecStart=%h/plugbeacon/plugbeacon-service
Restart=on-failure
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
```

Then:

```sh
systemctl --user daemon-reload
systemctl --user enable --now plugbeacon.service
systemctl --user status plugbeacon.service
journalctl --user -u plugbeacon.service -f
```

To keep schedules running when you are logged out, enable lingering:

```sh
sudo loginctl enable-linger "$USER"
```

Use `systemctl --user stop plugbeacon.service` (or **Service… → Stop**)
before switching the GUI to a local radio backend. A system-wide unit also
works, but then make sure the `beacon-send` permissions and the service
account can reach BlueZ; the user unit inherits your normal session.

To show the tray automatically after a desktop login, add `plugbeacon-gui`
to your desktop's autostart applications (for XDG desktops, create
`~/.config/autostart/plugbeacon.desktop` with `Exec=/path/to/plugbeacon-gui`).
That is a desktop session, not a system service: quitting the session or the
tray still stops the service. Use the systemd unit above when you need it to
run without a logged-in desktop.

### Supervise it with Task Scheduler (Windows)

Start the service at logon with Task Scheduler, or from an elevated prompt:

```bat
schtasks /Create /SC ONLOGON /DELAY 0000:30 ^
  /TN "PlugBeacon service" ^
  /TR "\"C:\Tools\plugbeacon\plugbeacon-service.cmd\"" ^
  /RL LIMITED /F
```

The 30-second delay lets the WinUSB dongle enumerate. Replace the path with
your project folder. Check it with:

```bat
schtasks /Query /TN "PlugBeacon service" /V /FO LIST
plugbeacon-ctl.cmd status
```

The GUI also starts a service when its tray starts. If you use the scheduled
task, set `PLUGBEACON_AUTO_SERVICE=0` for the GUI (for example with
`setx PLUGBEACON_AUTO_SERVICE 0`) so the two do not race for port 8766; the
GUI will then adopt the task's service and leave it running on exit.

Do not run two services or a second program that opens the same WinUSB
dongle. Stop the service with `plugbeacon-ctl.cmd service stop` before using
the GUI's local dongle path.

### Service files and security

The service binds to `127.0.0.1:8766` by default and writes
`service.json` with a random per-run token (mode `0600`). Every connection
must present that token. The protocol is plain JSON over local TCP; do not
bind it to a LAN address unless you tunnel it. `service.json` is removed
when the service stops cleanly. The client also reads the pre-rename
`globeplug-service` protocol and `~/.config/globeplug/service.json`, so a
daemon left running from the old version is adopted — Stop and Restart work
on it without killing the process by hand.

## Windows

Windows' own Bluetooth stack **cannot transmit** Tuya Beacon frames.
`BluetoothLEAdvertisementPublisher` rejects AD types `0x07` (Complete
List of 128-bit Service UUIDs) and `0x09` (Complete Local Name), which are
exactly the two sections a Tuya Beacon frame is built from. There is no
supported way around this in the WinRT API.

Windows therefore has two setups, and the first one needs **no Linux
computer at all**:

### Windows (standalone): a dedicated USB Bluetooth dongle

The app can drive a **second, cheap USB Bluetooth dongle** directly, using
raw HCI over WinUSB/libusb. This is a complete standalone path: Windows
scans and transmits through that dongle, with no Linux machine and no
Windows Bluetooth stack involved.

Requirements:

- a USB Bluetooth dongle you can dedicate to this app — a common CSR 4.0
  dongle is the safest choice. **Do not use your only Bluetooth adapter**
  if you still need Bluetooth for a mouse, keyboard, or headset;
- the dongle bound to **WinUSB** with [Zadig](https://zadig.akeo.ie/);
- `pyusb` and `libusb-package` (installed below).

Some dongles need their vendor firmware uploaded by the normal Windows
driver and may not work when bound to WinUSB; a generic CSR 4.0 dongle
avoids that problem.

Windows keeps its built-in adapter for the normal Bluetooth stack, so the
built-in radio cannot be used this way. The dedicated dongle is given
entirely to this app and will stop appearing in Windows Bluetooth
settings — that is expected.

#### Set up the dongle with Zadig

1. Plug in the dedicated dongle.
2. Download and run [Zadig](https://zadig.akeo.ie/) (no install needed).
3. In Zadig, open **Options → List All Devices**.
4. Pick the Bluetooth dongle from the dropdown. Match it by USB ID, not by
   a similar name — do **not** pick your built-in adapter, keyboard,
   mouse, or hub.
5. Set the target driver to **WinUSB** and click **Replace Driver**.
6. Unplug and replug the dongle.

To undo this later, open Device Manager, find the dongle, and
**Uninstall device** (or use Zadig's **Replace Driver** to restore the
original Bluetooth driver).

#### Install and start

1. Install Python 3 from <https://www.python.org/downloads/windows/>
   (the official installer includes Tkinter).
2. In the project folder:

   ```bat
   pip install -r requirements-windows.txt
   ```

3. Start the GUI with `plugbeacon-gui.cmd` or double-click
   `plugbeacon-gui.pyw` (no console window).
4. Open **Radio…**, choose **Use a USB Bluetooth dongle (standalone
   Windows raw HCI)**, select the dongle in the dropdown, and press
   **Apply**. If the list is empty, the dongle is not bound to WinUSB yet:
   repeat the Zadig steps and press **Refresh**.

The GUI then scans and sends through the dongle, and can pair a new plug
and control saved plugs exactly as on Linux. The selection is stored in
`%APPDATA%\PlugBeacon\radio.json`.

> **Permissions:** Windows must allow WinUSB access to the dongle. The
> Zadig driver install normally covers this. If the dongle is claimed by
> another program, close that program first; only one application can own
> it at a time.

### Windows (alternative): Linux radio bridge

If you already have a Linux machine with a Bluetooth adapter, run the GUI
on Windows and let the Linux machine do the radio work:

1. Run the GUI natively on Windows for the device list, pairing dialog,
   and key export/import.
2. Run `python3 -m plugbeacon.bridge` on the **Linux** machine.
3. Point the Windows GUI at that bridge with **Radio…**.

This alternative also works when `pyusb` is unavailable. It requires the
Linux machine to be running while you use the plugs.

### Scan-only fallback

If neither a WinUSB dongle nor a bridge is configured, Windows falls back
to WinRT for scanning only. The GUI still runs and can export/import keys,
but **On/Off and Pair are disabled** with an explanation, because WinRT
cannot broadcast the frames. Install the optional WinRT packages for this
fallback:

```bat
pip install -r requirements-windows-winrt.txt
```

### Run the radio bridge on Linux

On the Linux machine that has the Bluetooth adapter:

```sh
cd ~/plugbeacon                             # or wherever you unpacked it
./plugbeacon-bridge                         # 127.0.0.1:8765
# or, for another computer on the LAN:
./plugbeacon-bridge --host 0.0.0.0 --port 8765 --token 'choose-a-secret'
```

The bridge scans continuously and forwards advertisements to every
connected client. It accepts one-shot send requests and acknowledges each
frame.

Options:

| Option | Default | Meaning |
| --- | --- | --- |
| `--host` | `127.0.0.1` | bind address |
| `--port` | `8765` | TCP port |
| `--token` | *(empty)* | shared token clients must supply |
| `--adapter` | `hci0` | Bluetooth adapter used for scanning/sending |

Keep the default `127.0.0.1` bind and use an SSH tunnel when the two
machines are not on the same trusted network. If you bind to a LAN
address, set `--token`; the bridge prints a warning otherwise.

### Connect the Windows GUI

Click **Radio…**, choose **Use a Linux radio bridge**, and enter:

- **Bridge host** — the Linux machine's hostname or IP (or `127.0.0.1`
  when using an SSH tunnel);
- **Port** — `8765` unless you changed it;
- **Token** — the same value passed to `--token`, if any.

Press **Apply**. The GUI checks the connection before saving and switches
to the bridge for scanning and sending. The choice is stored in
`%APPDATA%\PlugBeacon\radio.json`.

You can also configure the bridge with environment variables, which
override the saved file:

```bat
set PLUGBEACON_BRIDGE=radio-host:8765
set PLUGBEACON_BRIDGE_TOKEN=choose-a-secret
plugbeacon-gui.cmd
```

To switch to a local USB dongle instead, open **Radio…** and choose
**Use a USB Bluetooth dongle** (or, for scanning only, the WinRT option).

### Security of the bridge

The bridge protocol is newline-delimited JSON over plain TCP; it is
**not encrypted**. Use it only on a trusted network, or tunnel it:

```sh
ssh -L 8765:127.0.0.1:8765 user@radio-host
```

Then point the GUI at `127.0.0.1:8765`. The token stops accidental or
casual connections but does not protect against network eavesdropping.
Anyone who can talk to the bridge can control your plugs.

## File locations

| File | Linux | Windows |
| --- | --- | --- |
| Device registry | `~/.config/plugbeacon/devices.json` | `%APPDATA%\PlugBeacon\devices.json` |
| Schedules | `~/.config/plugbeacon/schedules.json` | `%APPDATA%\PlugBeacon\schedules.json` |
| Service info + token | `~/.config/plugbeacon/service.json` | `%APPDATA%\PlugBeacon\service.json` |
| Web page settings | `~/.config/plugbeacon/web.json` | `%APPDATA%\PlugBeacon\web.json` |
| Service log | `~/.local/state/plugbeacon/service.log` | `%LOCALAPPDATA%\PlugBeacon\service.log` |
| Legacy single key | `~/.local/state/plugbeacon/key` | — |
| Old sequence state | `~/.local/state/plugbeacon/state.json` | — |
| Radio choice | `~/.config/plugbeacon/radio.json` | `%APPDATA%\PlugBeacon\radio.json` |
| Mesh keys + bulbs | `~/.config/plugbeacon/mesh.json` | `%APPDATA%\PlugBeacon\mesh.json` |

The registry is JSON keyed by MAC address. Its `format` is
`plugbeacon-keys`; each device stores `mac`, `name`, `key` (hex), and
`sequence`. Export files use the same structure plus a top-level
`exported` timestamp, so a registry can also be copied directly between
machines.

On Linux the key file is created with mode `0600`. Mesh backups use the
`bulbctl-config` format, include the mesh keys plus one or all bulbs, and
are also written with mode `0600`. The CLI honours `PLUGBEACON_KEY` (legacy
single-key file) and `PLUGBEACON_STATE` (legacy sequence file) if you migrate
from the command-line-only version.

### Renamed from GlobePlug

The project used to be called **GlobePlug** (`globeplug`). Everything —
package, commands, environment variables, configuration directory, and
the internal protocol name — now uses **PlugBeacon**:

| Before | Now |
| --- | --- |
| `globeplug-gui`, `globeplug-ctl`, `globeplug-tray` | `plugbeacon-gui`, `plugbeacon-ctl`, `plugbeacon-tray` |
| `globeplug-setup`, `globeplug-service`, `globeplug-bridge` | `plugbeacon-setup`, `plugbeacon-service`, `plugbeacon-bridge` |
| `GLOBEPLUG_*` environment variables | `PLUGBEACON_*` |
| `~/.config/globeplug/` | `~/.config/plugbeacon/` |
| `%APPDATA%\GlobePlug\` | `%APPDATA%\PlugBeacon\` |
| `~/.local/state/globeplug/` | `~/.local/state/plugbeacon/` |

Your data is carried over automatically. On the first run, if
`~/.config/globeplug` still exists, PlugBeacon copies `devices.json`,
`schedules.json`, and `radio.json` into `~/.config/plugbeacon` (and the
legacy `key` / `state.json` into the new state directory). Existing files
in the new location are never overwritten. A marker,
`.migrated-from-globeplug`, records the copy so nothing is resurrected
after you delete the old directory.

The runtime files are **not** copied: `service.json` holds a per-run port
and token, and `tray.lock` belongs to the old process. Both are recreated
when needed. The old `GLOBEPLUG_*` variables are still read as a fallback,
so existing scripts keep working; `PLUGBEACON_*` wins when both are set.

Two things to do once:

1. A service left running by the old version is detected through
   `~/.config/globeplug/service.json` and reused, so you can press
   **Restart** in **Service…** (or run `./plugbeacon-ctl service
   restart`) to replace it. If that file is gone and the port stays busy,
   stop the old daemon first: `./globeplug-ctl service stop` with the old
   files still in place, or `pkill -f globeplug.service` afterwards. Then
   start PlugBeacon normally.
2. Update any systemd unit, Task Scheduler entry, or desktop shortcut to
   the new `plugbeacon-*` commands. The commands themselves no longer
   include the old names.

To start from an empty configuration instead of migrating, set
`PLUGBEACON_NO_MIGRATE=1` for the first run, or delete
`~/.config/globeplug` first. Once the new installation has been checked,
the old `~/.config/globeplug` and `~/.local/state/globeplug` directories
can be removed.

## Command-line tools

### `plugbeacon-ctl` (registry + service + schedules)

Use `./plugbeacon-ctl` (Linux) or `plugbeacon-ctl.cmd` (Windows) for
multi-device control, the background service, and schedules:

```sh
./plugbeacon-ctl devices
./plugbeacon-ctl on
./plugbeacon-ctl off DC:23:4F:4E:BF:05
./plugbeacon-ctl status
./plugbeacon-ctl service start|stop|restart|status|log
./plugbeacon-ctl schedule list|next|add|enable|disable|remove|run
./plugbeacon-ctl scan --seconds 10
```

It reads the same registry as the GUI and stores schedules in
`schedules.json`. Add `--json` before the subcommand for machine-readable
output, e.g. `./plugbeacon-ctl --json status`.

### `plugbeacon-tray`

Runs only the tray indicator, without the main window:

```sh
./plugbeacon-tray
```

Right-click for start/stop/restart and **Show PlugBeacon**. This requires
`pystray` and Pillow (see the tray section above). Only one tray icon can
run at a time; if the GUI is already open, use its icon instead.

### Legacy `./plug` CLI

The original single-device CLI remains available for scripting:

```sh
./plug on          # switch the plug on
./plug off         # switch the plug off
./plug status      # scan and report the plug state
./plug provision   # once: replace the default key with a random one
```

Options: `--repeats N` (frames per command, default 6) and
`--hold S` (seconds per frame, default 0.4). This early CLI is pinned to
the MAC address it was developed against (`DC:23:4F:4E:BF:05`) and uses
the legacy single-key/state files rather than the GUI registry. Use the
GUI or `plugbeacon-ctl` for several devices or any other MAC address.

Typical result:

```
$ ./plug on
key: personalised
sent ON 1/6
...
plug should now be ON
$ ./plug status
plug DC:23:4F:4E:BF:05: ready (status 0x04, rssi -44 dBm)
local key: personalised
```

## How it works

The plug is a Tuya Beacon device (AK801 stack). A command is a 31-byte
BLE advertising frame:

- AD type 9: `ff:ff:ff:ff:ff:ff` (base64 `////////`), a broadcast target;
- AD type 7: a 16-byte XXTEA-encrypted block.

Broadcast frames are decrypted with the plug's stored device key. The
plaintext block is:

```
cmd=7 (DOWNLOAD_DP) | crc(mac) | sequence(3) | dpid=1 | type=1 | len=1 | value | crc | tp
```

Using a broadcast target means the plug does not need to know this
computer as a paired remote, so no remote-binding step is required.

Provisioning uses command `2` (DOWNLOAD_BEACONKEY) in two broadcast
frames: `sn=0` carries the first 9 bytes of the new key, `sn=1` the last
7 bytes plus a CRC-16 of the full key. The second frame is encrypted with
the hybrid key that exists after the first half is installed, which is
what the firmware expects. Unprovisioned plugs accept these frames under
the SDK default key `jngwRugsvwtGN00a`.

The 24-bit sequence number is persisted per device in the registry so a
repeated command is not dropped by the plug's duplicate-sequence filter.
If no sequence is stored, the app derives one from the current time.

## Troubleshooting

- **`status` prints `pairing` (LED blinking).** The plug is inside its
  180-second pairing window and ignores normal commands. Wait for it to
  return to `ready`, or finish provisioning.
- **No devices appear.** Check `bluetoothctl show` (`Powered: yes`) and
  that `bluetoothd` is running. BlueZ discovery can take 8–10 seconds to
  produce the first advertisement; the GUI scans continuously.
- **Commands appear to be ignored but the plug shows `ready`.** Increase
  **Frames** and **Hold**, move closer, and make sure the key is correct
  (compare the key fingerprint with the machine that provisioned it).
- **No tray icon.** Install `pystray` and Pillow (`sudo apt install
  python3-pystray`, or `python3 -m pip install pystray Pillow`) and make
  sure the GUI has a graphical session. On GNOME, enable an AppIndicator
  / status-notifier extension; on Windows the icon may be in the
  notification-area overflow. If the GUI log says “another PlugBeacon tray
  icon is already running”, quit the standalone `plugbeacon-tray` first.
  If left-clicking the icon opens a menu instead of the window, try
  `PLUGBEACON_TRAY_BACKEND=gtk` (classic X11 tray) or use **Show
  PlugBeacon** in the menu on AppIndicator desktops.
- **Cinnamon: the tray menu opens only intermittently.** Cinnamon exposes
  both an XEmbed tray and an AppIndicator host. Its XEmbed forwarding sends
  synthetic button events, which can make a `Gtk.StatusIcon` menu lose its
  pointer grab and close immediately. PlugBeacon picks the AppIndicator
  backend on Cinnamon automatically; check that the GUI log says
  `Tray icon ready (_appindicator)` and that *System Settings → General →
  Enable support for indicators* is on. To compare, force the other path
  with `PLUGBEACON_TRAY_BACKEND=gtk` (the menu then uses the popup signal's
  button and timestamp) or `PLUGBEACON_TRAY_BACKEND=appindicator`.
- **Linux: “Tkinter is not available for this Python” /
  `ModuleNotFoundError: No module named 'tkinter'`.** The `python3`
  running the GUI has no Tk bindings. Install the OS package —
  `python3-tk` on Debian/Ubuntu, `python3-tkinter` on Fedora, `tk` on
  Arch, `python3-tk` on openSUSE — then re-run. Tkinter cannot be
  installed with `pip`; in a virtualenv create it with
  `python3 -m venv --system-site-packages`. Verify with
  `python3 -c "import tkinter; print(tkinter.TkVersion)"`. A headless
  server also needs a display (or X forwarding). As a last resort,
  `PLUGBEACON_TK` can point at a directory containing a matching
  `tkinter` package and its `lib-dynload`.
- **`beacon-send: command not found` / permission denied, or
  `write opcode ...: Operation not permitted`.** Follow the install and
  `setcap` steps above and check with
  `getcap /usr/local/bin/beacon-send`. It must show both `cap_net_raw`
  and `cap_net_admin`. File capabilities are **per machine and per file**:
  re-run `setcap` after copying or rebuilding the binary, and install it
  outside home directories if `/home` is mounted with `nosuid`. Running
  `./plugbeacon-setup` fixes and verifies this automatically; use
  `./plugbeacon-setup --check` to diagnose without changing anything. When
  a send fails with this error, the GUI opens a repair dialog with the
  exact commands and a **Copy fix commands** button; the CLI and service
  log print the same suggestions.
- **Windows says "Sending unavailable" / "scan only".** No raw-HCI dongle
  is selected or the WinRT fallback is active. Bind a dedicated USB dongle
  to WinUSB with Zadig, then choose it under **Radio…**, or connect a
  Linux bridge.
- **Windows cannot open the dongle.** It is not bound to WinUSB, or another
  program owns it. Re-run Zadig (**WinUSB → Replace Driver**), close other
  Bluetooth tools, and press **Refresh** in **Radio…**.
- **The dongle disappeared from Windows Bluetooth settings.** Expected
  after binding it to WinUSB; this app now owns it. Use a different dongle
  if you still need Windows Bluetooth.
- **Bridge says "invalid bridge token".** The GUI token and
  `--token` value must match exactly, or both must be empty.
- **Bridge connection drops.** The GUI reconnects automatically; check
  that the Linux machine stays awake and the network path is stable.
- **Service says "the background service is not running".** Open
  **Service…** and press **Start**, or run
  `./plugbeacon-ctl service start`. Check the tail in the dialog or
  `./plugbeacon-ctl service log`.
- **Service starts but the radio is unavailable.** Another process may own
  the dongle. Stop the GUI's local radio mode or any other Bluetooth tool,
  then restart the service. On Windows the WinUSB dongle can only be open
  in one process.
- **Schedules did not run.** The service must be running at the scheduled
  time. A run missed by more than its grace window is deliberately skipped;
  check the service log and **Schedules…** for the next run. The GUI does
  not run schedules when the service is stopped.
- **Times are off after a DST change.** Check that the computer's time zone
  is correct. On Windows install `tzdata` (included in
  `requirements-windows.txt`) so `zoneinfo` has the IANA database.
- **`cannot bind 127.0.0.1:8766: Address already in use` / `port 8766 …
  already in use`.** Something else owns the service port. Usually it is a
  PlugBeacon service left running by the old GlobePlug version, or by an
  earlier session whose `service.json` is gone. PlugBeacon automatically
  reuses a running daemon when the old `service.json` is still in
  `~/.config/globeplug/`; otherwise stop the stray process:

  ```sh
  ./plugbeacon-ctl service status
  ./plugbeacon-ctl service stop
  pkill -f globeplug.service      # daemon started before the rename
  pkill -f plugbeacon.service     # current daemon
  fuser -k 8766/tcp               # last resort: whatever owns the port
  ```

  Then press **Start** again. Identify the owner first with
  `ss -ltnp 'sport = :8766'`. Never start the service with `sudo`: its
  `service.json` (port + token) is per-user, so a root-owned daemon is
  invisible to the GUI, which then tries to bind the same port. Windows:
  end the stray Python process in Task Manager.
- **Two services fight over the radio.** Run only one. Check
  `./plugbeacon-ctl status`; stop a stray service with
  `./plugbeacon-ctl service stop` before starting another.

- **The Bulb controls panel says `No module named 'bleak'` or
  `cryptography`.**
  Mesh dependencies are optional and are not installed for the interpreter
  that started the service. Follow [Requirements](#requirements). The service
  prefers a system Python that can see `bleak`/`cryptography`/`dbus`/`gi`,
  then a project `.venv`; set `PLUGBEACON_SERVICE_PYTHON` to override it.
- **The service still uses a project `.venv` after installing the distro
  packages.** The `.venv` is only a fallback, but launching the GUI from it
  also starts the service there. Start PlugBeacon with the system `python3`,
  remove the `.venv` after stopping the service (`rm -rf .venv`), or set
  `PLUGBEACON_SERVICE_PYTHON=python3` so the system packages are used.
- **The service reports `python3-dbus is not installed` while using a
  virtual environment.** The venv was created without
  `--system-site-packages`, so it can see `bleak` but not the system BlueZ
  bindings. Recreate it with `python3 -m venv --system-site-packages .venv`.
  Tuya sends may still work, but discovery and the plug table will not.
- **Tuya commands fail with `LE Set Advertising Enable ... status 0x0c`
  while the Bulb controls panel is open.** Current PlugBeacon releases
  the mesh proxy link before every Tuya send. If you see this on an older
  build, close the Bulb controls panel first or update.
- **`another PlugBeacon instance or the old bulbctl tools are already using
  ...mesh.json`.** Only one process may own the mesh state and sequence
  cursor. Close `bulbgui`, `bulbctl`, another PlugBeacon service, or the
  standalone mesh project before using mesh bulbs.
- **The device list has no bulbs.** The mesh file contains no bulbs yet.
  Put the lamp into factory-reset mode, choose **Add device… → Mesh bulb…**,
  scan, and provision it; or **Import…** a mesh backup. The lamp itself is
  not changed by forgetting a bulb in PlugBeacon.
- **The mesh scan finds nothing.** Reset the lamp again (off/on five times)
  so it advertises as unprovisioned; a bulb that is already in a mesh, or
  still powered from another network, does not appear. Keep it close to the
  computer and scan again.
- **A mesh schedule did nothing at 20:00.** Schedules fire only while the
  background service runs. With the tray lifecycle that means PlugBeacon was
  open; for unattended schedules, supervise the service with systemd or Task
  Scheduler.

## Notes

- Frames are broadcast. After provisioning only the keys stored on your
  computers work; before provisioning, any nearby Tuya Beacon device that
  still uses the default key could react too.
- The plug does not advertise its relay state, so `ready` means "reachable
  and accepting commands", not "currently on".
- The codec, transports, bridge, registry, GUI, and raw-HCI transmitter
  live in `plugbeacon/` and `native/`; the `tools/` scripts were used to
  identify the protocol and are not needed for normal operation.

## License

PlugBeacon is released under the MIT License; see [LICENSE](LICENSE).

The Tuya Beacon codec contains code derived from Tuya's MIT-licensed SDK.
Its notice is kept in [`plugbeacon/LICENSE-Tuya`](plugbeacon/LICENSE-Tuya).

The optional Bluetooth Mesh stack vendors MIT-licensed `btmesh` and phase-0
provisioning code by David Simon under `plugbeacon/mesh/`. Its notice is
kept in [`plugbeacon/mesh/LICENSE-btmesh`](plugbeacon/mesh/LICENSE-btmesh);
see [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) for the dependency
licences.

Product and company names mentioned in this project (including Globe,
Tuya, and Bluetooth) are trademarks of their respective owners. They are
used only to describe compatibility and the protocol being implemented.
