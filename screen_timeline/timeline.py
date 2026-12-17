"""Session journal and the final self-describing bundle.

While recording, events are appended to a journal as they are detected. The
journal is an internal crash-safe log. When the session ends it is turned
into the bundle: a clean chronological timeline with removed noise left out,
a readable summary, a manifest and a README that explains everything to a
reader who knows nothing else about the recording.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import threading
from bisect import bisect_right
from pathlib import Path
from typing import Any

from . import BUNDLE_SCHEMA, __version__
from .durable import atomic_write_text, fsync_directory
from .detector import STATE_TRIGGERS

JOURNAL_NAME = ".journal.jsonl"
DOC_FILES = ("README.md", "TIMELINE.md", "timeline.jsonl", "manifest.json")

MIN_ACTIVITY_MS = 1000


def iso_time(epoch_ms: int) -> str:
    """UTC timestamp with millisecond precision."""
    moment = _dt.datetime.fromtimestamp(epoch_ms / 1000.0, tz=_dt.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{epoch_ms % 1000:03d}Z"


def offset_label(ms: int) -> str:
    """Offset from session start as +HH:MM:SS.mmm."""
    ms = max(0, int(ms))
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    return f"+{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def duration_label(ms: int) -> str:
    ms = max(0, int(ms))
    if ms < 1000:
        return f"{ms} ms"
    if ms < 60_000:
        return f"{ms / 1000:.1f} s"
    if ms < 3_600_000:
        minutes, rest = divmod(ms, 60_000)
        return f"{minutes} min {rest // 1000} s"
    hours, rest = divmod(ms, 3_600_000)
    return f"{hours} h {rest // 60_000} min"


class Journal:
    """Append-only event log, flushed and fsynced after every event.

    The journal is the only record of what happened, so a battery that dies
    between two events may lose the one being written but nothing before it:
    every completed line is on the storage before the next frame is taken.
    """

    def __init__(self, session_dir: Path):
        self.path = session_dir / JOURNAL_NAME
        session_dir.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.path, "a", encoding="utf-8")
        self._lock = threading.Lock()
        fsync_directory(session_dir)

    def write(self, event_type: str, ts_ms: int, **fields: Any) -> None:
        record = {"ts": int(ts_ms), "type": event_type, **fields}
        line = json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n"
        with self._lock:
            self._handle.write(line)
            self._handle.flush()
            self.sync()

    def sync(self) -> None:
        try:
            os.fsync(self._handle.fileno())
        except OSError:
            pass

    def close(self) -> None:
        try:
            self._handle.flush()
            self.sync()
        finally:
            self._handle.close()


def read_journal(session_dir: Path) -> list[dict[str, Any]]:
    """Load journal events, skipping a torn last line left by a crash."""
    events: list[dict[str, Any]] = []
    path = session_dir / JOURNAL_NAME
    if not path.exists():
        return events
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and "ts" in record and "type" in record:
                events.append(record)
    return events


def _pct(fraction: float) -> float:
    return round(float(fraction) * 100.0, 3)


def build_timeline(journal: list[dict[str, Any]], tap_effect_ms: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Turn journal events into the clean timeline and its summary.

    Removed transients are left out, each state frame learns how long it
    stayed on screen, and each touch learns whether the screen reacted.
    """
    start = next((e for e in journal if e["type"] == "session_start"), None)
    if start is None:
        raise ValueError("the journal has no session start")
    origin = int(start["ts"])
    live = start.get("source") == "live"
    resumed_from = start.get("resumed_from")
    end = next((e for e in reversed(journal) if e["type"] == "session_end"), None)
    last_ts = max(int(e["ts"]) for e in journal)
    end_ts = int(end["ts"]) if end else last_ts

    dropped: set[str] = set()
    promoted: set[str] = set()
    for event in journal:
        if event["type"] == "transient":
            dropped.update(event.get("dropped", []))
        elif event["type"] == "promote":
            promoted.add(event["id"])
    motions = sorted(
        (e for e in journal if e["type"] == "motion"), key=lambda e: int(e["start"])
    )
    # A span matters when it produced a frame or lasted long enough to be a
    # visible animation. Shorter spans without a frame are flickers: the
    # touch indicator, a cursor, encoder noise.
    spans = [
        (int(m["start"]), int(m["end"]))
        for m in motions
        if int(m.get("stored", 0)) > 0 or int(m["end"]) - int(m["start"]) >= MIN_ACTIVITY_MS
    ]
    motion_starts = [start_ms for start_ms, _ in spans]
    transients = [e for e in journal if e["type"] == "transient"]

    def next_motion_after(ts: int) -> int | None:
        index = bisect_right(motion_starts, ts)
        return motion_starts[index] if index < len(motion_starts) else None

    def changing_before(ts: int) -> int:
        """How long the screen had been changing when the frame at ``ts`` appeared."""
        # Motion spans never overlap (the detector runs one at a time), so
        # the nearest span that starts at or before ``ts`` is the only one
        # that can contain it.
        index = bisect_right(motion_starts, ts) - 1
        if index >= 0:
            start_ms, end_ms = spans[index]
            if start_ms <= ts <= end_ms:
                return ts - start_ms
        return 0

    def base(ts: int, kind: str) -> dict[str, Any]:
        record: dict[str, Any] = {"t_ms": ts - origin, "type": kind}
        if live:
            record["time"] = iso_time(ts)
        return record

    records: list[tuple[int, int, dict[str, Any]]] = []
    order = 0
    counts = {
        "frames": 0, "state_frames": 0, "sample_frames": 0, "returns": 0, "touches": 0,
        "touches_without_effect": 0, "transients_removed": 0, "frames_removed_as_transient": len(dropped),
        "capture_gaps": 0, "storage_pauses": 0,
    }
    total_bytes = 0

    for event in journal:
        kind = event["type"]
        ts = int(event["ts"])
        order += 1
        if kind == "frame":
            if event["id"] in dropped:
                continue
            trigger = "settled" if event["id"] in promoted else event["trigger"]
            is_state = trigger in STATE_TRIGGERS
            record = base(ts, "frame")
            record.update(
                {
                    "id": event["id"],
                    "file": event["file"],
                    "class": "state" if is_state else "sample",
                    "trigger": trigger,
                    "change_pct": _pct(event.get("change", 0.0)),
                    "region": event.get("box"),
                    "width": event.get("width"),
                    "height": event.get("height"),
                }
            )
            if is_state:
                following = next_motion_after(ts)
                record["changing_ms"] = changing_before(ts)
                record["dwell_ms"] = (following if following is not None else end_ts) - ts
            counts["frames"] += 1
            counts["state_frames" if is_state else "sample_frames"] += 1
            total_bytes += int(event.get("bytes", 0))
            records.append((ts, order, record))
        elif kind == "return":
            record = base(ts, "return")
            record.update({"same_as": event["same_as"], "away_ms": int(event.get("away_ms", 0))})
            following = next_motion_after(ts)
            record["dwell_ms"] = (following if following is not None else end_ts) - ts
            counts["returns"] += 1
            records.append((ts, order, record))
        elif kind == "motion":
            if int(event.get("stored", 0)) > 0:
                continue
            motion_start, motion_end = int(event["start"]), int(event["end"])
            if motion_end - motion_start < MIN_ACTIVITY_MS:
                continue
            if any(int(t["start"]) <= motion_start and motion_end <= int(t["ts"]) for t in transients):
                continue
            record = base(motion_start, "activity")
            record.update(
                {
                    "duration_ms": motion_end - motion_start,
                    "peak_change_pct": _pct(event.get("peak", 0.0)),
                    "note": "screen was animating but ended with no new content",
                }
            )
            records.append((motion_start, order, record))
        elif kind == "transient":
            record = base(int(event["start"]), "transient_removed")
            record.update(
                {
                    "kind": event["kind"],
                    "duration_ms": ts - int(event["start"]),
                    "region": event.get("box"),
                    "frames_removed": len(event.get("dropped", [])),
                    "frames_kept": event.get("kept", []),
                }
            )
            counts["transients_removed"] += 1
            records.append((int(event["start"]), order, record))
        elif kind == "touch":
            down, up = int(event["down"]), int(event["up"])
            reacted = any(down - 50 <= value <= up + tap_effect_ms for value in motion_starts)
            inside = any(int(t["start"]) - tap_effect_ms <= down <= int(t["ts"]) for t in transients)
            record = base(down, "touch")
            record.update(
                {
                    "gesture": event["gesture"],
                    "x": event["x"],
                    "y": event["y"],
                    "duration_ms": up - down,
                    "effect": "screen_changed" if reacted else "none",
                }
            )
            if event["gesture"] == "swipe":
                record["x_end"] = event["x_end"]
                record["y_end"] = event["y_end"]
            if inside:
                record["during_removed_transient"] = True
            counts["touches"] += 1
            if not reacted:
                counts["touches_without_effect"] += 1
            records.append((down, order, record))
        elif kind == "capture_gap":
            record = base(int(event["start"]), "capture_gap")
            record.update({"duration_ms": ts - int(event["start"]), "reason": event.get("reason", "")})
            counts["capture_gaps"] += 1
            records.append((int(event["start"]), order, record))
        elif kind == "storage_pause":
            record = base(int(event["start"]), "storage_pause")
            record.update({"duration_ms": ts - int(event["start"]), "frames_not_stored": int(event.get("suppressed", 0))})
            counts["storage_pauses"] += 1
            records.append((int(event["start"]), order, record))
        elif kind == "battery_stop":
            # The recorder shut itself down before the phone could die; the
            # bundle says so instead of ending without an explanation.
            record = base(ts, "battery_stop")
            record.update({"percent": event.get("percent")})
            counts["battery_stops"] = counts.get("battery_stops", 0) + 1
            records.append((ts, order, record))

    records.sort(key=lambda entry: (entry[0], entry[1]))
    timeline = [record for _, _, record in records]

    summary: dict[str, Any] = {
        "schema": BUNDLE_SCHEMA,
        "generator": f"screen-timeline {__version__}",
        "session_id": start.get("session_id", ""),
        "source": "live" if live else "recorded",
        "duration_ms": end_ts - origin,
        "complete": end is not None,
        "end_reason": (end or {}).get("reason", "interrupted"),
        # The screen size is only known once a frame has been decoded, which
        # for live capture happens after the start event was written.
        "screen": start.get("screen") or (end or {}).get("screen"),
        "device": start.get("device"),
        "touch_log": start.get("touch_log", "unavailable"),
        "counts": counts,
        "frame_bytes": total_bytes,
        "detection": start.get("detection", {}),
        "image_format": start.get("image_format", "jpg"),
        "files": {"readme": "README.md", "timeline": "timeline.jsonl", "summary": "TIMELINE.md", "frames": "frames/"},
    }
    if resumed_from:
        # The session that this one continues after an interruption, so a
        # reader can follow the whole story across a reboot.
        summary["resumed_from"] = str(resumed_from)
    if live:
        summary["started_at"] = iso_time(origin)
        summary["ended_at"] = iso_time(end_ts)
    return summary, timeline


def _region_text(region: list[float] | None) -> str:
    if not region:
        return ""
    x0, y0, x1, y1 = region
    return f"x {x0 * 100:.0f}-{x1 * 100:.0f} %, y {y0 * 100:.0f}-{y1 * 100:.0f} %"


def render_timeline_md(summary: dict[str, Any], timeline: list[dict[str, Any]]) -> str:
    lines = [
        f"# Timeline of session {summary['session_id']}",
        "",
        "Chronological list of everything in `timeline.jsonl`. Offsets count from the start of the session.",
        "`README.md` explains every term used here.",
        "",
    ]
    for record in timeline:
        stamp = offset_label(record["t_ms"])
        kind = record["type"]
        if kind == "frame":
            if record["trigger"] == "initial":
                what = "first screen"
            elif record["trigger"] == "resized":
                what = "screen size changed"
            elif record["trigger"] == "recovered":
                what = "frame recovered after an interruption; the recording gap around it is not covered"
            else:
                what = f"{record['change_pct']:g} % of the screen changed"
                region = _region_text(record.get("region"))
                if region:
                    what += f" ({region})"
            if record["class"] == "state":
                tail = ""
                if record.get("changing_ms", 0) >= 1000:
                    tail = f", after {duration_label(record['changing_ms'])} of continuous change"
                tail += f". Stayed {duration_label(record['dwell_ms'])}."
                label = "state"
            else:
                tail = ". Sample taken while the screen kept changing."
                label = "sample"
            lines.append(f"- `{stamp}` **{label}** [{record['id']}]({record['file']}): {what}{tail}")
        elif kind == "return":
            lines.append(
                f"- `{stamp}` **return** to the screen shown in {record['same_as']} after "
                f"{duration_label(record['away_ms'])} away. Stayed {duration_label(record['dwell_ms'])}."
            )
        elif kind == "touch":
            where = f"({record['x'] * 100:.0f} %, {record['y'] * 100:.0f} %)"
            if record["gesture"] == "swipe":
                where += f" to ({record['x_end'] * 100:.0f} %, {record['y_end'] * 100:.0f} %)"
            effect = "screen changed" if record["effect"] == "screen_changed" else "no visible effect"
            extra = ", part of a removed transient" if record.get("during_removed_transient") else ""
            lines.append(
                f"- `{stamp}` touch: {record['gesture'].replace('_', ' ')} at {where}, "
                f"{record['duration_ms']} ms, {effect}{extra}."
            )
        elif kind == "activity":
            lines.append(
                f"- `{stamp}` activity for {duration_label(record['duration_ms'])} without new content "
                f"(peak {record['peak_change_pct']:g} % of the screen), for example a loading indicator."
            )
        elif kind == "transient_removed":
            name = "banner over the top of the screen" if record["kind"] == "banner" else "brief detour"
            lines.append(
                f"- `{stamp}` removed transient: {name} for {duration_label(record['duration_ms'])}, "
                f"then the previous screen returned. {record['frames_removed']} frame(s) removed."
            )
        elif kind == "capture_gap":
            lines.append(
                f"- `{stamp}` capture gap of {duration_label(record['duration_ms'])}: {record['reason'] or 'stream interrupted'}."
            )
        elif kind == "storage_pause":
            lines.append(
                f"- `{stamp}` storing paused for {duration_label(record['duration_ms'])} because free space was "
                f"critically low. {record['frames_not_stored']} frame(s) were not stored."
            )
        elif kind == "battery_stop":
            percent = record.get("percent")
            level = f" at {percent} %" if percent is not None else ""
            lines.append(
                f"- `{stamp}` the recorder shut itself down{level}: the battery was draining and reached its "
                "stop threshold, so the session ended cleanly while there was still power to write the bundle."
            )
    return "\n".join(lines) + "\n"


def render_readme(summary: dict[str, Any]) -> str:
    counts = summary["counts"]
    detection = summary.get("detection", {})
    live = summary["source"] == "live"
    settle = detection.get("settle_ms", 400)
    burst = detection.get("burst_interval_ms", 1000)
    brief = detection.get("brief_detour_max_ms", 1500)
    banner_ms = detection.get("banner_max_ms", 8000)
    banner_zone = int(round(float(detection.get("banner_zone", 0.25)) * 100))
    ignore_top = float(detection.get("ignore_top", 0.0)) * 100
    ignore_bottom = float(detection.get("ignore_bottom", 0.0)) * 100
    tap_effect = detection.get("tap_effect_ms", 1500)
    transients_dropped = bool(detection.get("drop_transients", True))
    screen = summary.get("screen") or {}
    device = summary.get("device") or {}

    facts = [
        f"- Session id: `{summary['session_id']}`",
        f"- Source: {'a phone screen observed live' if live else 'a recorded phone screen session, processed afterwards'}",
    ]
    if live:
        facts.append(f"- Started: {summary['started_at']} (UTC), ended: {summary['ended_at']} (UTC)")
    facts.append(f"- Duration: {duration_label(summary['duration_ms'])} ({summary['duration_ms']} ms)")
    if screen:
        facts.append(f"- Screen size in the frames: {screen.get('width')} x {screen.get('height')} pixels")
    if device.get("model"):
        facts.append(f"- Device: {device['model']}, Android {device.get('release', '?')}")
    facts.append(
        f"- Frames: {counts['frames']} ({counts['state_frames']} states, {counts['sample_frames']} samples), "
        f"returns to an earlier screen: {counts['returns']}"
    )
    if summary.get("touch_log") == "available":
        facts.append(
            f"- Touches logged: {counts['touches']}, of which {counts['touches_without_effect']} had no visible effect"
        )
    else:
        facts.append("- Touches: not logged in this session")
    facts.append(
        f"- Transients removed: {counts['transients_removed']} ({counts['frames_removed_as_transient']} frames)"
    )
    if not summary.get("complete", True):
        facts.append("- The recording was interrupted before a clean stop. Everything up to the interruption is here.")
    elif summary.get("end_reason") == "decoder_stopped_early":
        facts.append(
            "- The source file could not be read to its end: the decoder stopped early, so everything after "
            "the last entry below is missing from this bundle."
        )
    elif summary.get("end_reason") == "battery low":
        facts.append("- The session ended on its own because the battery reached the configured stop threshold.")

    time_fields = (
        "`t_ms` is milliseconds since the session started. `time` is the same instant as a UTC wall-clock time."
        if live
        else "`t_ms` is the position in the recording in milliseconds. There is no wall-clock time for this session."
    )
    precision = (
        "Timestamps are taken when a frame arrives from the screen encoder, which is typically within a few "
        "tens of milliseconds of the change appearing on screen."
        if live
        else "Timestamps are the presentation times of the frames in the recording."
    )

    text = f"""# Screen timeline bundle

This folder is a complete, self-contained record of what happened on a phone screen during one session.
It was produced automatically by fixed rules, without any AI summarising or guessing. Nothing outside this
folder is needed to understand it, and nothing outside this folder should be assumed.

## Facts about this session

{chr(10).join(facts)}

## Files

- `README.md`: this explanation.
- `TIMELINE.md`: the whole session as a readable chronological list. Start here.
- `timeline.jsonl`: the same content as structured data, one JSON object per line, in chronological order.
- `manifest.json`: the facts above plus the detection settings, for programs.
- `frames/`: the screenshots. Each one is referenced from the timeline by its `file` path.

## How the session was reduced

The screen was observed continuously, but a screenshot was kept only when the screen actually changed:

- When the screen changed and then stood still for {settle} ms, the settled screen was kept as a **state** frame.
- While the screen kept changing without pause (streaming text, scrolling, video), a **sample** frame was
  kept every {burst} ms, and the final settled screen was kept as a state.
- While nothing changed, nothing was kept. Idle time costs no frames, whether it lasted a second or hours.
- Changes inside the top {ignore_top:g} % of the screen (status bar: clock, battery, signal) {'and the bottom ' + format(ignore_bottom, 'g') + ' % ' if ignore_bottom else ''}were ignored.
- Very small changes, such as a blinking text cursor or a counting timer, do not create frames on their own.

Because of this, the frames are not evenly spaced in time. The time between two entries is real and is
part of the record.

## Reading the timeline

Every entry has a `type`. {time_fields}

| type | meaning |
| --- | --- |
| `frame` | A screenshot. `class` is `state` (a screen that settled) or `sample` (taken during continuous change). `change_pct` is the share of the screen that differs from the previous kept frame and `region` is the bounding box of that change as `[x0, y0, x1, y1]` fractions of the screen. A state has `changing_ms`: how long the screen had been changing without pause before it settled into this state, and `dwell_ms`: how long the state then stayed before the next change began. |
| `return` | The screen came back to exactly the screen of an earlier frame (`same_as`) after `away_ms`. No new screenshot was stored, the earlier one applies. `dwell_ms` as for a state. |
| `touch` | A finger contact: `gesture` is `tap`, `long_press` or `swipe`, `x` and `y` are fractions of the screen in the phone's natural portrait orientation. `effect` is `screen_changed` if the screen began to change within {tap_effect} ms, otherwise `none`. |
| `activity` | The screen was animating for `duration_ms` (at least one second) but ended with no new content, as a loading indicator or progress animation does. |
| `transient_removed` | A short excursion that ended on the screen it started from. See the next section. |
| `capture_gap` | The recorder lost the screen stream for `duration_ms`. Changes during a gap are missing. |
| `storage_pause` | Storing was suspended because the phone was nearly out of space. Changes during it are missing. |

Frame ids increase in the order frames were captured. A missing id means that frame was removed as a transient.

## The human behind the screen

A person operated this phone, so the record contains human behaviour that is not part of what the apps did:

- **Pauses.** A long `dwell_ms` on a state means nothing changed on screen. The person may have been
  reading, thinking, distracted, or away. It does not mean the app was busy. An app that is working
  usually shows an `activity` entry or sample frames instead.
- **Touches without effect.** A `touch` with `effect: none` is most likely a missed or accidental tap.
- **Detours.** A state with a short `dwell_ms` followed by a `return` is most likely a wrong turn that
  was corrected: a mis-tap, an accidental navigation, a menu opened and closed.
- **Editing.** While text is typed and corrected, samples can show intermediate wording. The state that
  follows is the final wording.
- **Overlays.** Screens that are not part of the task can appear in frames: notifications, permission
  dialogs, consent banners, the keyboard, the white touch indicator dot.

{'Two kinds of noise were removed automatically and are listed as `transient_removed`:' if transients_dropped else 'Two kinds of noise are marked as `transient_removed` but their frames were kept (`frames_kept`):'}

- `brief_detour`: the screen changed and was back on the previous screen within {brief} ms.
- `banner`: something appeared only in the top {banner_zone} % of the screen and was gone within {banner_ms} ms,
  as a notification banner does.

Everything else is kept and left for the reader to judge with the signals above.

## Limits of this record

- It records pixels, not meaning. Whether a change matters is not decided here.
- {precision}
- Text in the frames is not transcribed. Read the screenshots to get the text.
- Screens that apps protect from capture (payment, some password fields) appear black.
- Sound is not recorded.
- A change smaller than about {float(detection.get('min_change_settled', 0.0002)) * 100:g} % of the screen that is not followed by anything else is not stored on its own.

## Suggested way to use this bundle

1. Read `TIMELINE.md` from top to bottom to get the sequence and the timing.
2. Open the state frames in order. They are the screens that mattered long enough to settle.
3. Use sample frames to follow content that streamed or scrolled between two states.
4. Use `touch` entries to tell what the person did from what the app did on its own.
5. Treat times between entries as measurements: they show how long each step took.
"""
    return text


def write_bundle_docs(session_dir: Path, tap_effect_ms: int) -> tuple[dict[str, Any], list[Path]]:
    """Write README.md, TIMELINE.md, timeline.jsonl and manifest.json from the journal."""
    journal = read_journal(session_dir)
    summary, timeline = build_timeline(journal, tap_effect_ms)
    outputs = {
        "timeline.jsonl": "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in timeline),
        "TIMELINE.md": render_timeline_md(summary, timeline),
        "README.md": render_readme(summary),
        "manifest.json": json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
    }
    written: list[Path] = []
    for name, content in outputs.items():
        written.append(atomic_write_text(session_dir / name, content))
    return summary, written


def file_digest(path: Path) -> tuple[int, str]:
    """Size and SHA-256 of a file."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
            size += len(block)
    return size, digest.hexdigest()
