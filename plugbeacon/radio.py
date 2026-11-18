"""Raw-HCI transmitter for exact Tuya Beacon advertising frames.

BlueZ's LEAdvertisement1 API cannot put a custom local name and a 128-bit
service UUID into the same legacy advertising payload, and it refuses those
AD types in the raw `Data` property.  Tuya Beacon receivers parse the
advertising payload directly, so we use a tiny set-capability helper.
"""
import os
import shlex
import shutil
import subprocess

_NAME = "beacon-send"
CAPABILITIES = "cap_net_raw,cap_net_admin"
_SEARCH = (
    os.environ.get("BEACON_SEND"),
    "/usr/local/bin/beacon-send",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "native", "beacon-send"),
)


def helper_path():
    for path in _SEARCH:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return shutil.which(_NAME)


def available():
    return helper_path() is not None


def project_root() -> str:
    """The folder containing ``plugbeacon-setup`` and ``native/``."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def missing_helper_message() -> str:
    root = project_root()
    return (
        "The beacon-send helper was not found.\n"
        "\n"
        "It is the small program that transmits the Bluetooth frame.\n"
        "Install it once on this computer:\n"
        "\n"
        f"  cd {shlex.quote(root)}\n"
        "  sudo ./plugbeacon-setup\n"
        "\n"
        "Setup compiles native/beacon-send.c and installs it in\n"
        "/usr/local/bin with the required capabilities."
    )


def _permission_advice(path: str) -> str:
    lines = [
        "Linux blocked raw Bluetooth access.",
        "",
        "How to fix it:",
        "",
        "1. Run the setup script once on this computer:",
        f"     cd {shlex.quote(project_root())}",
        "     sudo ./plugbeacon-setup",
        "",
        "   Setup verifies the helper and prints the path it fixed.",
        "",
        "2. Or add the capabilities to the helper in use:",
        f"     sudo setcap {CAPABILITIES}+ep {shlex.quote(path)}",
        f"     getcap {shlex.quote(path)}",
        "",
        "   Both commands should mention cap_net_admin and cap_net_raw.",
        "",
        "3. Try again. The GUI does not need to be restarted.",
        "",
        "Notes:",
        "  - File capabilities are lost when the helper is copied,",
        "    rebuilt, or replaced. Re-run setup after deploying.",
        "  - Do not run the GUI or the service with sudo.",
    ]
    if _nosuid(path):
        lines += [
            "",
            "This helper is on a nosuid filesystem, so file capabilities",
            "are ignored there. Install it in /usr/local/bin instead:",
            f"     cd {shlex.quote(project_root())}",
            "     sudo ./plugbeacon-setup --force",
        ]
    return "\n".join(lines)


def _adapter_advice() -> str:
    return (
        "The Bluetooth adapter could not be used.\n"
        "\n"
        "Check that an adapter exists and is powered:\n"
        "\n"
        "  bluetoothctl list\n"
        "  bluetoothctl show\n"
        "\n"
        "Then open Radio… and choose the right adapter.\n"
        "If the background service is running, stop it before using the\n"
        "local radio: both cannot own the same dongle."
    )


def _timeout_advice() -> str:
    return (
        "The adapter did not answer the raw HCI command.\n"
        "\n"
        "Try again, move the plug closer, and check that the adapter is\n"
        "not busy in another program. If the background service is\n"
        "running, stop it before using the local radio."
    )


def _nosuid(path: str) -> bool:
    if os.name != "posix":
        return False
    try:
        flags = os.statvfs(path).f_flag
    except OSError:
        return False
    return bool(flags & getattr(os, "ST_NOSUID", 0))


def describe_failure(detail: str, path: str | None = None) -> str:
    """Return repair suggestions for a helper error, or an empty string."""
    lowered = detail.lower()
    if ("operation not permitted" in lowered
            or "permission denied" in lowered):
        chosen = path or helper_path() or "beacon-send"
        return _permission_advice(chosen)
    if ("no such device" in lowered or "no bluetooth adapter" in lowered
            or "adapter" in lowered):
        return _adapter_advice()
    if "timed out" in lowered:
        return _timeout_advice()
    return ""


def error_title(detail: str) -> str | None:
    """A short dialog title for a helper error, or ``None`` if unknown."""
    lowered = detail.lower()
    if ("operation not permitted" in lowered
            or "permission denied" in lowered):
        return "Bluetooth permission problem"
    if "helper" in lowered and "not found" in lowered:
        return "beacon-send helper missing"
    if "no such device" in lowered or "adapter" in lowered:
        return "Bluetooth adapter problem"
    if "timed out" in lowered:
        return "Bluetooth send timed out"
    return None


def _helper_from_message(detail: str) -> str | None:
    """Find the helper path printed in an earlier advice block."""
    marker = f"sudo setcap {CAPABILITIES}+ep "
    for line in detail.splitlines():
        line = line.strip()
        if not line.startswith(marker):
            continue
        try:
            words = shlex.split(line)
        except ValueError:
            return None
        if len(words) >= 4:
            return words[3]
    return None


def _root_from_message(detail: str) -> str | None:
    """Find the project path printed in an earlier advice block."""
    for line in detail.splitlines():
        line = line.strip()
        if not line.startswith("cd "):
            continue
        try:
            words = shlex.split(line)
        except ValueError:
            return None
        if len(words) >= 2:
            return words[1]
    return None


def repair_commands(detail: str, path: str | None = None) -> str:
    """Commands to copy from an error dialog, ready to paste in a shell."""
    lowered = detail.lower()
    root = _root_from_message(detail) or project_root()
    if ("operation not permitted" in lowered
            or "permission denied" in lowered):
        chosen = (_helper_from_message(detail) or path or helper_path()
                  or "beacon-send")
        return "\n".join([
            f"cd {shlex.quote(root)}",
            "sudo ./plugbeacon-setup",
            "",
            f"sudo setcap {CAPABILITIES}+ep {shlex.quote(chosen)}",
            f"getcap {shlex.quote(chosen)}",
        ])
    if "helper" in lowered and "not found" in lowered:
        return f"cd {shlex.quote(root)}\nsudo ./plugbeacon-setup"
    if "no such device" in lowered or "adapter" in lowered:
        return "bluetoothctl list\nbluetoothctl show"
    return ""


def send(sender: bytes, frame: bytes, hold=0.7, adapter="hci0"):
    """Advertise one 31-byte frame using the virtual remote's sender address."""
    if len(sender) != 6:
        raise ValueError("sender must be 6 bytes")
    if len(frame) != 31:
        raise ValueError("frame must be 31 bytes")

    path = helper_path()
    if not path:
        raise RuntimeError(missing_helper_message())

    cmd = [path, sender.hex(), frame.hex(), str(int(hold * 1000)), adapter]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=15)
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"beacon-send failed: {exc}\n\n{missing_helper_message()}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"beacon-send timed out after 15s.\n\n{_timeout_advice()}"
        ) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or "unknown error"
        advice = describe_failure(detail, path)
        if advice:
            detail = f"{detail}\n\n{advice}"
        raise RuntimeError(f"beacon-send failed: {detail}")
    return True
