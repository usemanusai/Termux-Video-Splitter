"""The program behind the fake adb client that ``fake_adb.install`` writes."""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

PROBE_WORD = "screen-timeline-probe"
DEVICES_HEADER = "List of devices attached"
MDNS_HEADER = "List of discovered mdns services"


def _folder() -> Path:
    return Path(os.environ["FAKE_ADB_DIR"])


def _lines(name: str) -> list[str]:
    path = _folder() / name
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line]


def _devices() -> list[str]:
    lines = []
    for serial in _lines("ready"):
        lines.append(f"{serial}\tdevice")
    for serial in _lines("unauthorized"):
        lines.append(f"{serial}\tunauthorized")
    return lines


def _remember_connected(address: str) -> None:
    ready = _lines("ready")
    if address not in ready:
        ready.append(address)
        (_folder() / "ready").write_text("\n".join(ready) + "\n", encoding="utf-8")
    _log(f"connect {address}: connected")


def _log(message: str) -> None:
    with (_folder() / "log").open("a", encoding="utf-8") as handle:
        handle.write(message + "\n")


def _time_limit(command: str) -> int:
    match = re.search(r"--time-limit[= ]([0-9]+)", command)
    return int(match.group(1)) if match else 180


def _sleep_forever() -> None:
    """Stay alive until the caller kills us, like an unbounded recording."""
    while True:
        time.sleep(0.05)


def _props() -> dict[str, str]:
    props: dict[str, str] = {}
    for line in _lines("props"):
        key, _, value = line.partition("=")
        props[key] = value
    return props


def _voice(serial: str) -> bool:
    """Does this serial answer a command?"""
    return serial not in _lines("silent")


def main(argv: list[str]) -> int:
    with (_folder() / "calls").open("a", encoding="utf-8") as handle:
        handle.write(" ".join(argv) + "\n")
    if not argv:
        print("adb")
        return 0
    if argv[0] in ("start-server", "kill-server"):
        print("daemon started")
        return 0
    if argv[0] == "devices":
        print(DEVICES_HEADER)
        for line in _devices():
            print(line)
        return 0
    if argv[0] == "mdns":
        print(MDNS_HEADER)
        kind = "mdns" if argv[-1] == "services" else "mdns-pairing"
        for address in _lines(kind):
            service = "_adb-tls-pairing._tcp." if kind == "mdns-pairing" else "_adb-tls-connect._tcp."
            print(f"adb-serial-{address.replace(':', '-')}\t{service}\t{address}")
        return 0
    if argv[0] == "connect":
        target = argv[1]
        if target in _lines("connectable"):
            _remember_connected(target)
            print(f"connected to {target}")
            return 0
        print(f"failed to connect to {target}: Connection refused")
        return 1
    if argv[0] == "pair":
        target = argv[1].split(":", 1)[-1]
        if target in [address.rsplit(":", 1)[-1] for address in _lines("mdns-pairing")]:
            print(f"Successfully paired to {argv[1]} [guid=adb-fake]")
            return 0
        print(f"Failed: unable to start pairing client: {argv[1]}")
        return 1
    if argv[0] == "reconnect":
        return 0
    if argv[0] == "su" and argv[1:2] == ["-c"]:
        return run_command(argv[2])
    if argv[0] == "-s":
        serial = argv[1]
        if not _voice(serial):
            print("error: device not found", file=sys.stderr)
            return 1
        rest = argv[2:]
        if rest[:1] == ["exec-out"] and "exec-out" in _lines("reject"):
            print("error: device does not support exec-out", file=sys.stderr)
            return 1
        if rest[:1] == ["exec-out"]:
            rest = rest[1:]
        if rest[:1] == ["shell"]:
            rest = rest[1:]
        return run_command(" ".join(rest))
    print("unknown command", file=sys.stderr)
    return 1


def run_command(command: str) -> int:
    """Answer one on-device command the way a real device would."""
    if command.startswith("getprop "):
        print(_props().get(command.split(" ", 1)[1], ""))
        return 0
    if command == "wm size":
        print("Physical size: 1080x2400")
        return 0
    if command.startswith("screenrecord"):
        refused = [flag for flag in _lines("reject") if flag in command]
        if refused:
            print(f"Unknown option: {refused[0]}", file=sys.stderr)
            return 1
        limit = _time_limit(command)
        if limit == 0 or limit > 30:
            # A real screenrecord with no short limit keeps recording until it
            # is killed, which is exactly what a probe must not wait for.
            _sleep_forever()
        time.sleep(min(limit, 0.3))
        print(PROBE_WORD)
        return 0
    print(PROBE_WORD)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
