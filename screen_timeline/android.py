"""Device access through ADB or root.

Android gives screen capture and raw input events only to the shell user or
root. From Termux that means either ``adb`` connected to the phone itself
through wireless debugging, or ``su`` on a rooted phone.

Reaching the phone is a search, not a single lookup: a wireless debugging
port changes on every reconnect, mDNS discovery is unreliable on several
Android versions, and a phone may be reachable over USB, over a fixed port,
over the port it used last time, or not at all. Every one of those addresses
is a candidate, and the first one that answers a real command wins.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass

from .config import CaptureConfig, state_dir

log = logging.getLogger("screen_timeline.android")


class DeviceError(RuntimeError):
    pass


_DEVICE_LINE = re.compile(r"^(\S+)\s+(device|offline|unauthorized|authorizing|connecting|no permissions.*)$")
_MDNS_LINE = re.compile(
    r"^(\S+)\s+(_adb(?:-tls-connect|-tls-pairing)?)\._tcp\.?\s+(\[?[0-9A-Fa-f:.]+\]?):([0-9]{2,5})\s*$"
)
_CONNECT_OK = re.compile(r"^(?:already )?connected to ", re.IGNORECASE)
_CONNECT_FAILED = re.compile(
    r"failed to connect|cannot connect|connection refused|no route to host|timed out|unable to connect",
    re.IGNORECASE,
)
_PAIR_OK = re.compile(r"^Successfully paired to ", re.IGNORECASE)
_PORT = re.compile(r"^[0-9]{2,5}$")
_PAIR_CODE = re.compile(r"^[0-9]{6}$")

UNLIMITED_RECORDING_SDK = 34
KNOWN_DEVICES = "adb-device.json"
PROBE_WORD = "screen-timeline-probe"

# Addresses that can only ever be the phone running Termux.
SELF_HOSTS = ("localhost", "127.0.0.1", "[::1]")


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


def adb_present() -> bool:
    return shutil.which("adb") is not None


def adb_start_server() -> None:
    """Make sure the adb daemon is up, restarting it when it is wedged."""
    if not adb_present():
        return
    try:
        _run(["adb", "start-server"], timeout=20)
        return
    except DeviceError as error:
        log.warning("adb start-server failed, restarting the daemon: %s", error)
    try:
        _run(["adb", "kill-server"], timeout=15)
        _run(["adb", "start-server"], timeout=20)
    except DeviceError as error:
        log.warning("the adb daemon could not be restarted: %s", error)


def mdns_services(kind: str = "connect") -> list[str]:
    """Addresses announced over mDNS, for connecting or for pairing."""
    wanted = f"_adb-tls-{kind}._tcp"
    found: list[str] = []
    for arguments in (["adb", "mdns", "services"], ["adb", "mdns", "check"]):
        try:
            result = _run(arguments, timeout=10)
        except DeviceError:
            continue
        for line in result.stdout.splitlines():
            match = _MDNS_LINE.search(line.strip())
            if not match:
                continue
            service, host, port = match.group(2), match.group(3), match.group(4)
            if f"{service}._tcp" != wanted:
                continue
            address = f"{host}:{port}"
            if address not in found:
                found.append(address)
    return found


def adb_mdns_candidates() -> list[str]:
    """Connect addresses announced by wireless debugging, if discovery works."""
    return mdns_services("connect")


def local_serial() -> str:
    """The serial of this phone, when Android exposes it to an app."""
    try:
        return _run(["getprop", "ro.serialno"], timeout=5).stdout.strip()
    except DeviceError:
        return ""


def known_serials() -> list[str]:
    """Serials that worked on this phone before, most recent first."""
    path = state_dir() / KNOWN_DEVICES
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    serials = data.get("serials") if isinstance(data, dict) else None
    return [value for value in serials if isinstance(value, str) and value] if isinstance(serials, list) else []


def remember_serial(serial: str) -> None:
    """Keep a working serial first for the next run, without growing forever."""
    if not serial:
        return
    path = state_dir() / KNOWN_DEVICES
    serials = [serial] + [value for value in known_serials() if value != serial]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"serials": serials[:4]}), encoding="utf-8")
    except OSError as error:
        log.warning("could not remember the adb serial: %s", error)


def _is_self(serial: str) -> bool:
    host = serial.rsplit(":", 1)[0] if ":" in serial else serial
    return host in SELF_HOSTS


def candidate_serials(configured: str = "") -> list[str]:
    """Every address worth trying for this phone, most likely first."""
    try:
        devices = adb_devices()
    except DeviceError as error:
        log.warning("adb devices failed: %s", error)
        devices = {}
    ready = [serial for serial, state in devices.items() if state == "device"]
    stalled = [serial for serial, state in devices.items() if state in ("offline", "unauthorized")]

    mine = local_serial()
    ordered: list[str] = []

    def add(serial: str) -> None:
        if serial and serial not in ordered:
            ordered.append(serial)

    # An explicit choice comes first, but the phone running Termux always wins
    # over a device that merely happens to be attached.
    if configured:
        add(configured)
    if mine:
        for serial in ready:
            if serial == mine:
                add(serial)
    for serial in ready:
        if _is_self(serial):
            add(serial)
    # What worked last time is the cheapest guess at a port that changed.
    for serial in known_serials():
        add(serial)
    for serial in adb_mdns_candidates():
        add(serial)
    add("localhost:5555")
    add("127.0.0.1:5555")
    for serial in ready:
        add(serial)
    for serial in stalled:
        add(serial)
    return ordered


def probe_device(serial: str) -> bool:
    """Does the device answer a real command, not merely appear in the list?

    ``exec-out`` is the transport capture needs, but a few builds restrict
    it while ``shell`` still works; those get a second chance before the
    address is written off.
    """
    base = ["adb"] + (["-s", serial] if serial else [])
    for transport in ("exec-out", "shell"):
        try:
            result = _run(base + [transport, f"echo {PROBE_WORD}"], timeout=15)
        except DeviceError:
            continue
        if PROBE_WORD in (result.stdout or ""):
            return True
    return False


@dataclass(frozen=True)
class Attempt:
    target: str
    outcome: str

    @property
    def ok(self) -> bool:
        return self.outcome.startswith("answered")


def _try_candidate(serial: str, devices: dict[str, str]) -> str:
    """One address, one verdict. Everything here is allowed to fail quietly."""
    state = devices.get(serial)
    if state == "unauthorized":
        return "is unauthorized, accept the debugging prompt on the phone"
    if state == "offline":
        try:
            _run(["adb", "reconnect", "offline"], timeout=10)
        except DeviceError:
            pass
        state = adb_devices().get(serial)
    if state != "device" and ":" in serial:
        try:
            adb_connect(serial)
        except DeviceError as error:
            return f"could not be reached ({error})"
        state = adb_devices().get(serial)
        if state is None or state in ("offline", "connecting"):
            return "is not listening there"
        if state == "unauthorized":
            return "is unauthorized, accept the debugging prompt on the phone"
    if state != "device":
        return "is not a connected device"
    return "answered" if probe_device(serial) else "is listed but does not answer"


def find_device(configured: str = "") -> tuple[str, list[Attempt]]:
    """Try every path to the phone and return the first one that answers.

    Returns the serial and the full attempt list so a caller can report what
    was tried instead of a single opaque failure.
    """
    if not adb_present():
        raise DeviceError("adb is not installed. Run: pkg install android-tools")
    adb_start_server()
    try:
        devices = adb_devices()
    except DeviceError as error:
        devices = {}
        log.warning("adb devices failed: %s", error)
    attempts: list[Attempt] = []
    for serial in candidate_serials(configured):
        outcome = _try_candidate(serial, devices)
        attempts.append(Attempt(serial, outcome))
        if outcome.startswith("answered"):
            remember_serial(serial)
            if configured and serial != configured:
                log.warning("using %s instead of the configured %s", serial, configured)
            return serial, attempts
    raise DeviceError(summarise_attempts(attempts))


def summarise_attempts(attempts: list[Attempt]) -> str:
    if not attempts:
        return (
            "ADB found no device to try. Turn on Wireless debugging in Developer options on the "
            "phone and run the ADB setup from the live recording menu."
        )
    lines = ["ADB could not reach this phone. Every path was tried:"]
    lines += [f"  {attempt.target}: {attempt.outcome}" for attempt in attempts]
    lines.append(
        "Turn Wireless debugging off and on again, keep the Termux window open next to the "
        "settings page, and run the ADB setup from the live recording menu."
    )
    return "\n".join(lines)


def resolve_serial(configured: str) -> str:
    """Return the serial of a reachable device, or raise with every attempt."""
    serial, _ = find_device(configured)
    return serial


def pairing_candidates() -> list[str]:
    """Ports announced for pairing, so the code alone is enough to pair."""
    return mdns_services("pairing")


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
        sdk_text = ""
        for prop in ("ro.build.version.sdk", "ro.build.version.sdk_int", "ro.vendor.build.version.sdk"):
            try:
                sdk_text = self.run(f"getprop {prop}").strip()
            except DeviceError:
                continue
            if sdk_text.isdigit():
                break
        if not sdk_text.isdigit():
            raise DeviceError(f"this Android version does not report its SDK level ({sdk_text!r})")
        sdk = int(sdk_text)
        release = self._prop("ro.build.version.release")
        model = self._prop("ro.product.model") or self._prop("ro.product.name")
        size = ""
        try:
            for line in self.run("wm size").splitlines():
                if ":" in line:
                    size = line.split(":", 1)[1].strip()
        except DeviceError:
            size = ""
        return DeviceFacts(sdk=sdk, release=release, model=model, screen=size)

    def _prop(self, name: str) -> str:
        try:
            return self.run(f"getprop {name}").strip()
        except DeviceError:
            return ""

    def usable(self) -> bool:
        """Does this method actually reach a device right now?"""
        if self.method == "root" and shutil.which("su") is None:
            return False
        try:
            return self.run("echo " + PROBE_WORD, timeout=10).strip().endswith(PROBE_WORD)
        except DeviceError:
            return False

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
    return capture_command_variants(capture, time_limit_s)[0]


def capture_command_variants(capture: CaptureConfig, time_limit_s: int) -> list[str]:
    """Every spelling of the capture command worth trying, richest first.

    Flags have come and gone between Android versions and OEM builds, and
    screenrecord rejects an option it does not know instead of ignoring it,
    so a command is accepted only after it has been run for real.
    """
    limit = f"--time-limit {int(time_limit_s)}"
    size = f"--size {capture.size}" if capture.size else ""
    rate = f"--bit-rate {int(capture.bit_rate)}"
    variants = [
        "screenrecord --output-format=h264 " + " ".join(part for part in (rate, limit, size) if part) + " -",
        # Some builds reject --size when the requested one is not supported.
        "screenrecord --output-format=h264 " + " ".join(part for part in (rate, limit) if part) + " -",
        # Older builds cap the bit rate lower than the setting asks for.
        f"screenrecord --output-format=h264 {limit} -",
        f"screenrecord --output-format h264 {limit} -",
    ]
    return [variant for variant in dict.fromkeys(variants) if variant]
