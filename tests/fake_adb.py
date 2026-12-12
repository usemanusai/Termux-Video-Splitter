"""A scripted stand-in for the adb client, for testing device discovery.

Wireless debugging is the hard part of live recording and it cannot be
reproduced on a build machine, so the client is replaced by this program:
tests write the world it should describe (which serials exist, which
addresses answer a connect, which announced services exist) and then assert
that discovery finds the phone by itself.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

SCRIPT = """#!/bin/sh
exec "{python}" "{module}" "$@"
"""

SU_SCRIPT = """#!/bin/sh
if [ "$1" = "-c" ]; then
    exec "{python}" "{module}" su -c "$2"
fi
exit 1
"""

PROBE_WORD = "screen-timeline-probe"


def install(folder: Path) -> Path:
    """Write the fake adb into ``folder`` and return that folder."""
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "adb"
    script.write_text(
        SCRIPT.format(python=sys.executable, module=Path(__file__).with_name("fake_adb_main.py")),
        encoding="utf-8",
    )
    script.chmod(0o755)
    su = folder / "su"
    su.write_text(
        SU_SCRIPT.format(python=sys.executable, module=Path(__file__).with_name("fake_adb_main.py")),
        encoding="utf-8",
    )
    su.chmod(0o755)
    return folder


def world(folder: Path) -> "World":
    return World(folder)


class World:
    """The device world the fake client reports."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.folder.mkdir(parents=True, exist_ok=True)
        self.calls: list[list[str]] = []

    def _write(self, name: str, lines: list[str]) -> None:
        (self.folder / name).write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    def _read(self, name: str) -> list[str]:
        path = self.folder / name
        if not path.exists():
            return []
        return [line for line in path.read_text(encoding="utf-8").splitlines() if line]

    def ready(self, *serials: str) -> "World":
        self._write("ready", list(serials))
        return self

    def connectable(self, *addresses: str) -> "World":
        self._write("connectable", list(addresses))
        return self

    def announced(self, *addresses: str) -> "World":
        self._write("mdns", list(addresses))
        return self

    def pairing_announced(self, *addresses: str) -> "World":
        self._write("mdns-pairing", list(addresses))
        return self

    def unauthorized(self, *serials: str) -> "World":
        self._write("unauthorized", list(serials))
        return self

    def silent(self, *serials: str) -> "World":
        """Serials that appear connected but never answer a command."""
        self._write("silent", list(serials))
        return self

    def props(self, **values: object) -> "World":
        """Device properties the fake reports for ``getprop``."""
        self._write("props", [f"{key}={value}" for key, value in values.items()])
        return self

    def rejects(self, *flags: str) -> "World":
        """Screenrecord flags this build does not understand."""
        self._write("reject", list(flags))
        return self

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["FAKE_ADB_DIR"] = str(self.folder)
        env["PATH"] = str(self.folder) + os.pathsep + env.get("PATH", "")
        return env

    def recorded(self) -> list[str]:
        path = self.folder / "calls"
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()
