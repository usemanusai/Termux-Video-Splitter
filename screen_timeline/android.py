"""Device access through ADB or root.

Android gives screen capture and raw input events only to the shell user or
root. From Termux that means either ``adb`` connected to the phone itself
through wireless debugging, or ``su`` on a rooted phone.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass

from .config import CaptureConfig


class DeviceError(RuntimeError):
    pass


_DEVICE_LINE = re.compile(r"^(\S+)\s+(device|offline|unauthorized|authorizing|connecting|no permissions.*)$")
_MDNS_CONNECT = re.compile(r"_adb-tls-connect\._tcp\.?\s+(\[?[0-9A-Fa-f:.]+\]?):([0-9]{2,5})\s*$")
_CONNECT_OK = re.compile(r"^(?:already )?connected to ", re.IGNORECASE)
_PAIR_OK = re.compile(r"^Successfully paired to ", re.IGNORECASE)
_PORT = re.compile(r"^[0-9]{2,5}$")
_PAIR_CODE = re.compile(r"^[0-9]{6}$")

UNLIMITED_RECORDING_SDK = 34


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except FileNotFoundError as error:
        raise DeviceError(f"{argv[0]} is not installed") from error
    except subprocess.TimeoutExpired as error:
        raise DeviceError(f"{' '.join(argv[:3])} did not answer within {timeout:.0f} s") from error
    except OSError as error:
        raise DeviceError(f"cannot run {argv[0]}: {error}") from error


def adb_devices() -> dict[str, str]:
    """Serial to connection state for everything ``adb devices`` lists."""
    result = _run(["adb", "devices"], timeout=15)
    devices: dict[str, str] = {}
    for line in result.stdout.splitlines()[1:]:
        match = _DEVICE_LINE.match(line.strip())
        if match:
            devices[match.group(1)] = match.group(2)
    return devices


def adb_connect(serial: str) -> bool:
    result = _run(["adb", "connect", serial], timeout=20)
    return bool(_CONNECT_OK.match((result.stdout or result.stderr).strip()))


def adb_pair(port: str, code: str) -> str:
    """Pair with the phone's own wireless debugging service."""
    if not _PORT.match(port):
        raise DeviceError("the pairing port must be a number such as 37145")
    if not _PAIR_CODE.match(code):
        raise DeviceError("the pairing code must be the six digits shown on screen")
    result = _run(["adb", "pair", f"localhost:{port}", code], timeout=30)
    text = (result.stdout + result.stderr).strip()
    if not any(_PAIR_OK.match(line.strip()) for line in text.splitlines()):
        raise DeviceError(f"pairing failed: {text or 'no answer from adb'}")
    return text


def adb_mdns_candidates() -> list[str]:
    """Connect addresses announced by wireless debugging, if discovery works."""
    try:
        result = _run(["adb", "mdns", "services"], timeout=10)
    except DeviceError:
        return []
    found: list[str] = []
    for line in result.stdout.splitlines():
        match = _MDNS_CONNECT.search(line.strip())
        if match:
            found.append(f"{match.group(1)}:{match.group(2)}")
    return found


def resolve_serial(configured: str) -> str:
    """Return the serial of a connected device, reconnecting when possible."""
    if shutil.which("adb") is None:
        raise DeviceError("adb is not installed. Run: pkg install android-tools")
    devices = adb_devices()
    if configured:
        if devices.get(configured) == "device":
            return configured
        if ":" in configured and adb_connect(configured):
            if adb_devices().get(configured) == "device":
                return configured
    else:
        ready = [serial for serial, state in devices.items() if state == "device"]
        if len(ready) == 1:
            return ready[0]
        if len(ready) > 1:
            raise DeviceError(
                "several devices are connected (" + ", ".join(ready) + "). Choose one in the settings."
            )
    for candidate in adb_mdns_candidates():
        if adb_connect(candidate) and adb_devices().get(candidate) == "device":
            return candidate
    states = ", ".join(f"{serial} is {state}" for serial, state in devices.items()) or "no device listed"
    raise DeviceError(
        "ADB is not connected to this phone (" + states + "). Turn on Wireless debugging in "
        "Developer options and run the ADB setup from the live recording menu."
    )


@dataclass(frozen=True)
class DeviceFacts:
    sdk: int
    release: str
    model: str
    screen: str


class DeviceShell:
    """Runs commands on the device as the shell user (adb) or as root (su)."""

    def __init__(self, method: str, serial: str = ""):
        if method not in ("adb", "root"):
            raise DeviceError(f"no device shell for capture method {method!r}")
        self.method = method
        self.serial = serial

    def argv(self, command: str, binary: bool = False) -> list[str]:
        """Command line that runs ``command`` on the device.

        ``binary`` selects ``exec-out`` for adb, which passes stdout through
        without any terminal translation.
        """
        if self.method == "root":
            return ["su", "-c", command]
        base = ["adb"]
        if self.serial:
            base += ["-s", self.serial]
        return base + ["exec-out" if binary else "shell", command]

    def run(self, command: str, timeout: float = 15) -> str:
        result = _run(self.argv(command), timeout=timeout)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            raise DeviceError(f"device command failed ({command.split()[0]}): {detail[-1] if detail else result.returncode}")
        return result.stdout

    def facts(self) -> DeviceFacts:
        sdk_text = self.run("getprop ro.build.version.sdk").strip()
        try:
            sdk = int(sdk_text)
        except ValueError as error:
            raise DeviceError(f"unexpected Android SDK level {sdk_text!r}") from error
        release = self.run("getprop ro.build.version.release").strip()
        model = self.run("getprop ro.product.model").strip()
        size = ""
        try:
            for line in self.run("wm size").splitlines():
                if ":" in line:
                    size = line.split(":", 1)[1].strip()
        except DeviceError:
            size = ""
        return DeviceFacts(sdk=sdk, release=release, model=model, screen=size)

    def get_show_touches(self) -> str:
        return self.run("settings get system show_touches").strip()

    def set_show_touches(self, value: str) -> None:
        if value not in ("0", "1"):
            value = "0"
        self.run(f"settings put system show_touches {value}")

    def stop_screenrecord(self) -> None:
        """Ask leftover screenrecord processes to finish."""
        try:
            self.run("pkill -INT screenrecord", timeout=5)
        except DeviceError:
            pass


def screenrecord_command(capture: CaptureConfig, time_limit_s: int) -> str:
    """The on-device command that writes H.264 to stdout."""
    parts = [
        "screenrecord",
        "--output-format=h264",
        f"--bit-rate {int(capture.bit_rate)}",
        f"--time-limit {int(time_limit_s)}",
    ]
    if capture.size:
        parts.append(f"--size {capture.size}")
    parts.append("-")
    return " ".join(parts)
