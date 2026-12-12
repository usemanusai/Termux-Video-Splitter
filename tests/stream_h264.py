"""Plays a prepared H.264 file the way ``screenrecord`` writes to stdout.

Each access unit is written in one piece at its scheduled time and nothing is
written while the screen is idle. Used as the capture command in end-to-end
tests of the live pipeline.

usage: stream_h264.py STREAM.h264 SCHEDULE.json [--limit SECONDS] [--epoch FILE]

With ``--epoch`` the first run stores its start time in FILE and later runs
continue from the matching position, which is how a restarted capture behaves
(the stream must then be all-intra so it can start at any picture).
"""

from __future__ import annotations

import json
import os
import sys
import time


def split_access_units(data: bytes) -> list[bytes]:
    starts: list[tuple[int, int, int]] = []
    position = 0
    while True:
        index = data.find(b"\x00\x00\x01", position)
        if index < 0 or index + 4 >= len(data):
            break
        begin = index - 1 if index > 0 and data[index - 1] == 0 else index
        starts.append((begin, data[index + 3] & 0x1F, data[index + 4]))
        position = index + 3
    units: list[bytes] = []
    current: int | None = None
    pending: int | None = None
    for begin, nal_type, first in starts:
        if nal_type in (1, 5):
            if first & 0x80:
                unit_start = pending if pending is not None else begin
                if current is not None:
                    units.append(data[current:unit_start])
                current = unit_start
            pending = None
        elif pending is None:
            pending = begin
    if current is not None:
        units.append(data[current:])
    return units


def main() -> int:
    arguments = sys.argv[1:]
    limit = None
    epoch_file = None
    if "--limit" in arguments:
        at = arguments.index("--limit")
        limit = float(arguments[at + 1])
        del arguments[at : at + 2]
    if "--epoch" in arguments:
        at = arguments.index("--epoch")
        epoch_file = arguments[at + 1]
        del arguments[at : at + 2]
    stream_path, schedule_path = arguments
    with open(stream_path, "rb") as handle:
        units = split_access_units(handle.read())
    with open(schedule_path, encoding="utf-8") as handle:
        schedule = json.load(handle)
    if len(units) != len(schedule):
        sys.stderr.write(f"stream has {len(units)} access units, schedule has {len(schedule)}\n")
        return 2

    started = time.time()
    epoch = started
    if epoch_file:
        try:
            with open(epoch_file, encoding="utf-8") as handle:
                epoch = float(handle.read().strip())
        except (OSError, ValueError):
            with open(epoch_file, "w", encoding="utf-8") as handle:
                handle.write(repr(started))
    offset_ms = (started - epoch) * 1000.0

    # A restarted capture first shows the screen as it is right now.
    first = 0
    for index, at_ms in enumerate(schedule):
        if at_ms <= offset_ms:
            first = index
    out = sys.stdout.buffer
    try:
        for index in range(first, len(units)):
            due = epoch + schedule[index] / 1000.0
            if index == first:
                due = started
            while True:
                remaining = due - time.time()
                if limit is not None and time.time() - started >= limit:
                    return 0
                if remaining <= 0:
                    break
                time.sleep(min(remaining, 0.05))
            out.write(units[index])
            out.flush()
        while limit is None or time.time() - started < limit:
            time.sleep(0.05)
            if os.getppid() == 1:
                return 0
    except BrokenPipeError:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
