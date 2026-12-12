"""Battery awareness.

A phone that dies mid-recording loses nothing (the journal is fsynced and
recovery finishes the session), but a recording that ends cleanly ten
minutes earlier is still better: the bundle is written properly, the last
state is stored, and delivery starts at once. When ``termux-battery-status``
is available, the recorder checks the battery periodically and shuts down
cleanly before the phone does it the hard way.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass

log = logging.getLogger("screen_timeline.battery")

CHARGING_STATES = ("charging", "full", "charged")


@dataclass(frozen=True)
class BatteryState:
    percent: int
    charging: bool


def read_battery() -> BatteryState | None:
    """Ask Termux for the battery state, or None when it cannot be known."""
    program = shutil.which("termux-battery-status")
    if program is None:
        return None
    try:
        result = subprocess.run(
            [program], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        log.warning("termux-battery-status failed: %s", error)
        return None
    return parse_battery(result.stdout)


def parse_battery(text: str) -> BatteryState | None:
    """Read the JSON ``termux-battery-status`` prints, tolerating extra output."""
    text = text.strip()
    if not text:
        return None
    # The helper is a script and may print warnings before the JSON document.
    start = text.find("{")
    if start < 0:
        return None
    try:
        data = json.loads(text[start:])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    percent = data.get("percentage")
    if not isinstance(percent, (int, float)) or isinstance(percent, bool):
        return None
    status = str(data.get("status") or "unknown").lower()
    return BatteryState(percent=int(percent), charging=status in CHARGING_STATES)


def should_stop(state: BatteryState | None, threshold_percent: int) -> bool:
    """Stop cleanly at the threshold while the battery is draining.

    A threshold of 0 disables the check; a phone on the charger never stops.
    """
    if state is None or threshold_percent <= 0:
        return False
    return not state.charging and state.percent <= threshold_percent
