"""Touch logging from the kernel input stream (``getevent``).

Screenshots show where a tap landed only when the touch indicator happens to
be on screen. The raw event stream gives every touch with its position and
duration, so the timeline can say what was touched and whether the screen
reacted.
"""

from __future__ import annotations

import logging
import re
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Callable

from .android import DeviceError, DeviceShell
from .h264 import now_ms

log = logging.getLogger("screen_timeline.touch")

_EVENT_LINE = re.compile(
    r"^\[\s*([0-9]+\.[0-9]+)\]\s+(?:(/dev/input/\S+):\s+)?([0-9A-Za-z_]+)\s+([0-9A-Za-z_]+)\s+([0-9A-Za-z_]+)\s*$"
)
_ADD_DEVICE = re.compile(r"^add device [0-9]+:\s+(/dev/input/\S+)\s*$")
_AXIS_MAX = re.compile(r"(ABS_MT_POSITION_[XY]|0035|0036)\s*:\s*value\s+-?[0-9]+,\s*min\s+(-?[0-9]+),\s*max\s+(-?[0-9]+)")

_NUMERIC_CODES = {
    ("0003", "002f"): ("EV_ABS", "ABS_MT_SLOT"),
    ("0003", "0035"): ("EV_ABS", "ABS_MT_POSITION_X"),
    ("0003", "0036"): ("EV_ABS", "ABS_MT_POSITION_Y"),
    ("0003", "0039"): ("EV_ABS", "ABS_MT_TRACKING_ID"),
    ("0001", "014a"): ("EV_KEY", "BTN_TOUCH"),
    ("0000", "0000"): ("EV_SYN", "SYN_REPORT"),
}

TAP_MAX_MS = 350
MOVE_THRESHOLD = 0.03


@dataclass(frozen=True)
class TouchDevice:
    path: str
    min_x: int
    max_x: int
    min_y: int
    max_y: int


@dataclass(frozen=True)
class TouchEvent:
    """One finished finger contact, positions normalised to 0..1 of the panel."""

    gesture: str
    down_ms: int
    up_ms: int
    x: float
    y: float
    x_end: float
    y_end: float

    @property
    def duration_ms(self) -> int:
        return self.up_ms - self.down_ms


def parse_devices(listing: str) -> list[TouchDevice]:
    """Find multi-touch panels in ``getevent -lp`` output, touchscreens first."""
    devices: list[tuple[bool, TouchDevice]] = []
    path: str | None = None
    axes: dict[str, tuple[int, int]] = {}
    direct = False

    def finish() -> None:
        if path and "X" in axes and "Y" in axes:
            (min_x, max_x), (min_y, max_y) = axes["X"], axes["Y"]
            if max_x > min_x and max_y > min_y:
                devices.append((direct, TouchDevice(path, min_x, max_x, min_y, max_y)))

    for line in listing.splitlines():
        added = _ADD_DEVICE.match(line.strip())
        if added:
            finish()
            path, axes, direct = added.group(1), {}, False
            continue
        axis = _AXIS_MAX.search(line)
        if axis:
            key = "X" if axis.group(1) in ("ABS_MT_POSITION_X", "0035") else "Y"
            axes[key] = (int(axis.group(2)), int(axis.group(3)))
        if "INPUT_PROP_DIRECT" in line:
            direct = True
    finish()
    devices.sort(key=lambda entry: not entry[0])
    return [device for _, device in devices]


@dataclass
class _Pointer:
    down_s: float
    x: int
    y: int
    start_x: int
    start_y: int
    last_s: float
    travelled: float = 0.0
    has_position: bool = False


@dataclass
class GestureTracker:
    """Turns raw multi-touch protocol events into finished gestures.

    Supports the slot protocol (type B) used by current phones and falls back
    to ``BTN_TOUCH`` for single-touch panels that never send tracking ids.
    Device timestamps are monotonic seconds; ``to_wall_ms`` maps them to
    epoch milliseconds.
    """

    device: TouchDevice
    to_wall_ms: Callable[[float], int]
    _slot: int = 0
    _pointers: dict[int, _Pointer] = field(default_factory=dict)
    _pending_x: dict[int, int] = field(default_factory=dict)
    _pending_y: dict[int, int] = field(default_factory=dict)
    _axis_x: dict[int, int] = field(default_factory=dict)
    _axis_y: dict[int, int] = field(default_factory=dict)
    _lifted: list[int] = field(default_factory=list)
    _started: list[int] = field(default_factory=list)
    _uses_tracking_ids: bool = False

    def _norm(self, x: int, y: int) -> tuple[float, float]:
        nx = (x - self.device.min_x) / (self.device.max_x - self.device.min_x)
        ny = (y - self.device.min_y) / (self.device.max_y - self.device.min_y)
        return round(min(1.0, max(0.0, nx)), 4), round(min(1.0, max(0.0, ny)), 4)

    def feed(self, stamp_s: float, kind: str, code: str, value: str) -> list[TouchEvent]:
        kind, code = _NUMERIC_CODES.get((kind.lower(), code.lower()), (kind, code))
        if kind == "EV_ABS":
            try:
                number = int(value, 16)
            except ValueError:
                return []
            if code == "ABS_MT_SLOT":
                self._slot = number
            elif code == "ABS_MT_TRACKING_ID":
                self._uses_tracking_ids = True
                if number == 0xFFFFFFFF:
                    self._lifted.append(self._slot)
                else:
                    self._started.append(self._slot)
            elif code == "ABS_MT_POSITION_X":
                self._pending_x[self._slot] = number
                self._axis_x[self._slot] = number
            elif code == "ABS_MT_POSITION_Y":
                self._pending_y[self._slot] = number
                self._axis_y[self._slot] = number
            return []
        if kind == "EV_KEY" and code == "BTN_TOUCH" and not self._uses_tracking_ids:
            if value in ("DOWN", "00000001"):
                self._started.append(0)
            elif value in ("UP", "00000000"):
                self._lifted.append(0)
            return []
        if kind == "EV_SYN" and code == "SYN_REPORT":
            return self._commit(stamp_s)
        return []

    def _commit(self, stamp_s: float) -> list[TouchEvent]:
        events: list[TouchEvent] = []
        for slot in self._started:
            reported_x = self._pending_x.get(slot)
            reported_y = self._pending_y.get(slot)
            previous = self._pointers.get(slot)
            # A tap on a spot the panel has not moved away from since repeats
            # an unchanged axis, and the kernel leaves that axis out of the
            # report. The last value for the slot is the real position then;
            # falling back to the origin would put repeat taps in the corner.
            x = reported_x if reported_x is not None else (previous.x if previous else self._axis_x.get(slot))
            y = reported_y if reported_y is not None else (previous.y if previous else self._axis_y.get(slot))
            self._pointers[slot] = _Pointer(
                down_s=stamp_s,
                x=x if x is not None else 0,
                y=y if y is not None else 0,
                start_x=x if x is not None else 0,
                start_y=y if y is not None else 0,
                last_s=stamp_s,
                has_position=reported_x is not None and reported_y is not None,
            )
        for slot in set(self._pending_x) | set(self._pending_y):
            pointer = self._pointers.get(slot)
            if pointer is None or slot in self._started:
                continue
            new_x = self._pending_x.get(slot, pointer.x)
            new_y = self._pending_y.get(slot, pointer.y)
            if not pointer.has_position:
                # Some panels report the second coordinate one report later.
                pointer.start_x = new_x if slot in self._pending_x else pointer.start_x
                pointer.start_y = new_y if slot in self._pending_y else pointer.start_y
                pointer.has_position = True
            else:
                sx, sy = self._norm(pointer.x, pointer.y)
                ex, ey = self._norm(new_x, new_y)
                pointer.travelled += ((ex - sx) ** 2 + (ey - sy) ** 2) ** 0.5
            pointer.x, pointer.y, pointer.last_s = new_x, new_y, stamp_s
        for slot in self._lifted:
            pointer = self._pointers.pop(slot, None)
            if pointer is None:
                continue
            start = self._norm(pointer.start_x, pointer.start_y)
            end = self._norm(pointer.x, pointer.y)
            down_ms = self.to_wall_ms(pointer.down_s)
            up_ms = max(down_ms, self.to_wall_ms(stamp_s))
            distance = ((end[0] - start[0]) ** 2 + (end[1] - start[1]) ** 2) ** 0.5
            if max(distance, pointer.travelled) >= MOVE_THRESHOLD:
                gesture = "swipe"
            elif up_ms - down_ms <= TAP_MAX_MS:
                gesture = "tap"
            else:
                gesture = "long_press"
            events.append(TouchEvent(gesture, down_ms, up_ms, start[0], start[1], end[0], end[1]))
        self._started.clear()
        self._lifted.clear()
        self._pending_x.clear()
        self._pending_y.clear()
        return events


class ClockMapper:
    """Maps device monotonic timestamps to wall-clock milliseconds.

    Every event line arrives a little after it happened. The smallest
    observed difference between arrival time and device time is the best
    estimate of the true offset, so that minimum is used and refreshed
    periodically to follow clock drift.
    """

    def __init__(self, refresh_ms: int = 300_000):
        self._offset_ms: float | None = None
        self._refresh_ms = refresh_ms
        self._window_start = 0
        self._higher_run = 0

    def observe(self, stamp_s: float, arrival_ms: int) -> None:
        candidate = arrival_ms - stamp_s * 1000.0
        if self._offset_ms is None or arrival_ms - self._window_start > self._refresh_ms:
            self._offset_ms = candidate
            self._window_start = arrival_ms
            self._higher_run = 0
        elif candidate < self._offset_ms:
            self._offset_ms = candidate
            self._higher_run = 0
        elif candidate > self._offset_ms + 5.0:
            # The wall clock can step forward (an NTP sync shortly after
            # boot). One observation above the stored offset is noise, but a
            # run of them is the step: without adopting it, every touch
            # would carry a stamp minutes behind the frames until the whole
            # refresh window had passed.
            self._higher_run += 1
            if self._higher_run >= 10:
                self._offset_ms = candidate
                self._window_start = arrival_ms
                self._higher_run = 0
        else:
            self._higher_run = 0

    def to_wall_ms(self, stamp_s: float) -> int:
        if self._offset_ms is None:
            return now_ms()
        return int(round(stamp_s * 1000.0 + self._offset_ms))


def parse_event_line(line: str) -> tuple[float, str, str, str] | None:
    match = _EVENT_LINE.match(line.strip())
    if not match:
        return None
    return float(match.group(1)), match.group(3), match.group(4), match.group(5)


class TouchLogger:
    """Background reader of the device touch stream."""

    def __init__(self, shell: DeviceShell, on_touch: Callable[[TouchEvent], None]):
        self._shell = shell
        self._on_touch = on_touch
        self._stop = threading.Event()
        self._reconnect = threading.Event()
        self._process: subprocess.Popen | None = None
        self._thread = threading.Thread(target=self._run, name="touch-logger", daemon=True)
        self.device: TouchDevice | None = None
        self.state = "starting"
        self.touches = 0

    def replace_shell(self, shell: DeviceShell) -> None:
        """Follow the capture onto a different device or transport.

        The capture search can resolve a new wireless debugging port or fall
        back to root, and the touch stream has to come from the same place.
        """
        self._shell = shell
        self._reconnect.set()
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        self._thread.join(timeout=5.0)

    def _discover(self) -> TouchDevice | None:
        try:
            listing = self._shell.run("getevent -lp", timeout=15)
        except DeviceError as error:
            log.warning("touch logging unavailable: %s", error)
            return None
        devices = parse_devices(listing)
        return devices[0] if devices else None

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            if self.device is None or self._reconnect.is_set():
                self._reconnect.clear()
                self.device = self._discover()
                if self.device is None:
                    self.state = "unavailable"
                    log.warning("no multi-touch input device found yet, retrying in %.0f s", backoff)
                    self._stop.wait(backoff)
                    backoff = min(30.0, backoff * 2)
                    continue
                if self._stop.is_set():
                    # A stop that landed while the discovery ran must not be
                    # answered with a freshly spawned event reader.
                    break
                backoff = 1.0
            mapper = ClockMapper()
            tracker = GestureTracker(self.device, mapper.to_wall_ms)
            try:
                self._process = subprocess.Popen(
                    self._shell.argv(f"getevent -lt {self.device.path}", binary=True),
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
            except OSError as error:
                log.warning("cannot start touch logging: %s", error)
                self.state = "unavailable"
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 2)
                continue
            self.state = "running"
            assert self._process.stdout is not None
            for raw in iter(self._process.stdout.readline, b""):
                arrival = now_ms()
                parsed = parse_event_line(raw.decode("utf-8", "replace"))
                if parsed is None:
                    continue
                stamp_s, kind, code, value = parsed
                mapper.observe(stamp_s, arrival)
                for event in tracker.feed(stamp_s, kind, code, value):
                    self.touches += 1
                    try:
                        self._on_touch(event)
                    except Exception:  # noqa: BLE001 - a logging failure must not stop capture
                        log.exception("touch callback failed")
            self._process.wait()
            self._process = None
            if self._stop.is_set():
                break
            if not self._reconnect.is_set():
                # The stream died on its own: find the panel again, its path
                # can change when the device reconnects.
                self.device = None
                self.state = "reconnecting"
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 2)
        self.state = "stopped"
