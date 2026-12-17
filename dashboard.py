#!/usr/bin/env python3
"""Web dashboard for screen timeline bundles.

Run this on the machine that receives the sessions (a laptop or a server),
pointing it at the same folder ``receiver.py`` fills:

    python3 dashboard.py --dir ~/ScreenTimeline --port 8080 --token-file token.txt

It needs only Python 3.8 or newer and no other part of this project. Open it
in a browser with the token (the first visit can pass it as ``?token=...`` and
a cookie keeps it for the session), or call the JSON API with a bearer token
the way the phone does.

What it does, all derived from the bundles on disk:

  * a library of every session, with its counts and how it ended
  * a timeline viewer with inline screenshots and filters
  * an upload endpoint for session ``zip`` archives (browser or ``PUT``)
  * a dataset export: one JSON object per frame and per touch, including any
    OCR text that has been dropped into ``<session>/ocr/<frame id>.txt``
  * a skill export: a SKILL.md-style procedure reconstructed from the
    timeline itself - states, actions, transitions and their timings

The exports never mention a source video. A bundle is self-describing and
the dashboard's outputs are built only from what the bundle contains, so any
AI coding agent can consume them without further context.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import hmac
import io
import json
import math
import os
import re
import shutil
import ssl
import sys
import tempfile
import threading
import zlib
from typing import BinaryIO
import zipfile
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

SAFE_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Inside a session, hidden files such as the journal (".journal.jsonl") are
# part of the bundle, so the rules are traversal-only: no "." or "..", and
# nothing that looks like a leftover partial write.
BUNDLE_PART = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def as_number(value: object, default: float = 0.0) -> float:
    """The number a bundle field claims to be, or the default.

    Unlike :func:`as_int` this keeps fractions: coordinates and change
    percentages are floats in real bundles. JSON also admits values that
    parse to infinity or NaN (``1e309``); those are not numbers a bundle can
    mean, so they read as the default instead of blowing up later.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        number = float(value)
    except OverflowError:
        # An integer literal with more digits than a float can hold.
        return default
    return number if math.isfinite(number) else default


def as_int(value: object, default: int = 0) -> int:
    """The integer a bundle field claims to be, or the default.

    Bundle JSON is untrusted: a crafted manifest may carry a string or an
    object where a number belongs, and a server-side crash on that is worse
    than a coerced zero.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if isinstance(value, int):
        # Already exact, but only usable while it fits the arithmetic the
        # renderers do (they divide by 1000): anything past the float range
        # is not a duration a bundle can mean.
        try:
            float(value)
        except OverflowError:
            return default
        return value
    number = float(value)
    return int(number) if math.isfinite(number) else default


def as_dict(value: object) -> dict:
    """The object a bundle field claims to be, or an empty one."""
    return value if isinstance(value, dict) else {}


def as_str(value: object, default: str = "") -> str:
    """The string a bundle field claims to be, or the default."""
    return value if isinstance(value, str) else default


def safe_bundle_parts(parts: list[str]) -> bool:
    """Every part names a real file inside the session, never a traversal."""
    return all(
        BUNDLE_PART.match(part) and part not in (".", "..") and not part.endswith(".partial")
        for part in parts
    )
FRAME_ID = re.compile(r"^f[0-9]{6}$")
DEFAULT_MAX_BYTES = 4 * 1024 * 1024 * 1024
# A compressed upload is bounded by the request limit, but its unpacked
# contents are not: a hostile archive must not be able to fill the disk
# through the one token holder. A real session is orders of magnitude
# smaller than this.
UNPACKED_LIMIT_BYTES = 8 * 1024 * 1024 * 1024
MIN_TOKEN_LENGTH = 16
JOURNAL_NAME = ".journal.jsonl"
OCR_DIR = "ocr"
BUNDLE_SCHEMA = 1


# ---------------------------------------------------------------- session data


@dataclass(frozen=True)
class Session:
    """One session folder on disk and what its manifest says about it."""

    session_id: str
    directory: Path
    manifest: dict

    @property
    def started_ms(self) -> int:
        started = self.manifest.get("started_at")
        if isinstance(started, str):
            return iso_to_ms(started)
        # An imported session carries no wall-clock start, but its folder is
        # named from the local time the import ran, so the library can still
        # order it against the others.
        match = re.match(r"^(\d{8}-\d{6})", self.session_id)
        if match:
            try:
                moment = datetime.datetime.strptime(match.group(1), "%Y%m%d-%H%M%S")
                return int(moment.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)
            except ValueError:
                pass
        return 0

    @property
    def duration_ms(self) -> int:
        return as_int(self.manifest.get("duration_ms"))

    def timeline(self) -> list[dict]:
        return read_jsonl(self.directory / "timeline.jsonl")

    def ocr_text(self, frame_id: str) -> str:
        """The OCR text a consumer dropped for this frame, if any.

        The frame id comes from the bundle and the bundle is untrusted, so
        anything that is not a plain frame id reads as no text rather than as
        a path.
        """
        if not FRAME_ID.match(str(frame_id)):
            return ""
        path = self.directory / OCR_DIR / f"{frame_id}.txt"
        try:
            resolved = path.resolve()
            resolved.relative_to((self.directory / OCR_DIR).resolve())
        except (OSError, ValueError):
            return ""
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""


def _sha256_of(path: Path) -> str:
    """SHA-256 of a file, read in blocks so size never matters."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def iso_to_ms(stamp: str) -> int:
    """Parse the ISO timestamps the bundle writes, tolerating a missing zone."""
    import calendar
    import datetime

    try:
        moment = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return int(calendar.timegm(moment.utctimetuple()) * 1000 + moment.microsecond // 1000)


def read_jsonl(path: Path) -> list[dict]:
    """Read one JSON object per line, skipping a torn last line."""
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    events: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def load_sessions(root: Path) -> list[Session]:
    """Every folder that holds a readable manifest, newest first."""
    sessions: list[Session] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return sessions
    for entry in entries:
        manifest_path = entry / "manifest.json"
        if entry.name.startswith("."):
            # Hidden names belong to the upload machinery: a half-arrived
            # `.uploading` or a kept-back `.previous` must not show up as a
            # second copy of the session while it exists.
            continue
        if not entry.is_dir() or not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict) or not manifest.get("session_id"):
            continue
        sessions.append(Session(str(manifest["session_id"]), entry, manifest))
    sessions.sort(key=lambda session: (session.started_ms, session.session_id), reverse=True)
    return sessions


def find_session(root: Path, session_id: str) -> Session | None:
    if not SAFE_PART.match(session_id):
        return None
    directory = root / session_id
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict) or not manifest.get("session_id"):
        return None
    return Session(str(manifest["session_id"]), directory, manifest)


# --------------------------------------------------------------- dataset export


def dataset_lines(session: Session) -> list[dict]:
    """One record per frame and per touch, with OCR text where it exists.

    This is the training-shaped view of a session: what was on screen, when,
    what the human did, and (once an agent has filled the ``ocr`` folder) what
    the screen said. Frames that were removed as transients are not part of
    the timeline any more, so they are not part of the dataset either.
    """
    lines: list[dict] = []
    for record in session.timeline():
        kind = record.get("type")
        if kind == "frame":
            frame_id = str(record.get("id", ""))
            lines.append(
                {
                    "type": "frame",
                    "session_id": session.session_id,
                    "frame": frame_id,
                    "file": record.get("file"),
                    "url": "/file/" + quote(session.session_id) + "/"
                    + "/".join(quote(part) for part in str(record.get("file", "")).split("/")),
                    "t_ms": record.get("t_ms"),
                    "time": record.get("time"),
                    "class": record.get("class"),
                    "trigger": record.get("trigger"),
                    "change_pct": record.get("change_pct"),
                    "region": record.get("region"),
                    "dwell_ms": record.get("dwell_ms"),
                    "width": record.get("width"),
                    "height": record.get("height"),
                    "ocr": session.ocr_text(frame_id) or None,
                }
            )
        elif kind == "return":
            lines.append(
                {
                    "type": "return",
                    "session_id": session.session_id,
                    "t_ms": record.get("t_ms"),
                    "time": record.get("time"),
                    "same_as": record.get("same_as"),
                    "away_ms": record.get("away_ms"),
                }
            )
        elif kind == "touch":
            lines.append(
                {
                    "type": "touch",
                    "session_id": session.session_id,
                    "t_ms": record.get("t_ms"),
                    "time": record.get("time"),
                    "gesture": record.get("gesture"),
                    "x": record.get("x"),
                    "y": record.get("y"),
                    "x_end": record.get("x_end"),
                    "y_end": record.get("y_end"),
                    "duration_ms": record.get("duration_ms"),
                    "effect": record.get("effect"),
                }
            )
    return lines


def dataset_jsonl(session: Session) -> str:
    return "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in dataset_lines(session))


# ------------------------------------------------------------------ skill export


def skill_document(session: Session) -> str:
    """Reconstruct the on-screen procedure as a SKILL.md-style document.

    The reconstruction is mechanical and honest: a state is a screenshot the
    recorder kept because the screen had changed and settled; an action is a
    touch that had a visible effect between two states; a transition says
    which state an action led to. Repeated transitions are the loops worth
    knowing about. Everything is expressed in bundle terms - frame files,
    offsets, normalised coordinates - so the result is usable without the
    video, the phone, or this dashboard.
    """
    timeline = session.timeline()
    states = [r for r in timeline if r.get("type") == "frame" and r.get("class") == "state"]
    returns = [r for r in timeline if r.get("type") == "return"]
    state_by_id = {str(r.get("id")): r for r in states}

    # A touch that changed the screen acted on the state that was showing;
    # the next state the recorder kept is what the touch led to.
    transitions: dict[tuple[str, str, int, int], dict[str, object]] = {}
    current: str | None = None
    pending: tuple[str, str, int, int] | None = None
    for record in timeline:
        kind = record.get("type")
        if kind == "frame" and record.get("class") == "state":
            if pending is not None and current is not None:
                entry = transitions.setdefault(
                    pending, {"to": str(record.get("id")), "count": 0}
                )
                entry["count"] = int(entry["count"]) + 1  # type: ignore[call-overload]
                pending = None
            current = str(record.get("id"))
        elif kind == "return":
            # A return shows the earlier screen again without a new
            # screenshot; the touch that led back acted on that state.
            same = str(record.get("same_as") or "")
            if pending is not None and current is not None and same in state_by_id:
                entry = transitions.setdefault(pending, {"to": same, "count": 0})
                entry["count"] = int(entry["count"]) + 1  # type: ignore[call-overload]
                pending = None
            current = same if same in state_by_id else current
        elif kind == "touch" and record.get("effect") == "screen_changed":
            pending = (
                current or "",
                as_str(record.get("gesture")),
                round(as_number(record.get("x")) * 100),
                round(as_number(record.get("y")) * 100),
            )

    counts = as_dict(session.manifest.get("counts"))
    detection = as_dict(session.manifest.get("detection"))
    device = as_dict(session.manifest.get("device"))
    screen = as_dict(session.manifest.get("screen"))
    ocr_frames = sum(1 for r in states if session.ocr_text(str(r.get("id"))))
    gaps = [r for r in timeline if r.get("type") == "capture_gap"]

    lines: list[str] = []
    lines.append(f"# Skill: on-screen procedure from session {session.session_id}")
    lines.append("")
    lines.append(
        "Reconstructed from a screen timeline recording. Every claim below points at a screenshot "
        "in this bundle; nothing here depends on the original video or on the session having been "
        "recorded on this machine."
    )
    lines.append("")
    lines.append("## Facts")
    lines.append("")
    duration = session.duration_ms
    lines.append(f"- Duration: {duration / 1000:.0f} s, {session.manifest.get('source', 'live')} recording")
    if device:
        lines.append(
            f"- Device: {as_str(device.get('model'), 'unknown')}, Android "
            f"{as_str(device.get('release'), '?')}, SDK {as_int(device.get('sdk'))}"
        )
    if screen:
        lines.append(f"- Screen: {as_int(screen.get('width'))}x{as_int(screen.get('height'))}")
    lines.append(
        f"- {counts.get('frames', 0)} screenshots kept "
        f"({counts.get('state_frames', 0)} states, {counts.get('sample_frames', 0)} samples), "
        f"{counts.get('returns', 0)} returns, {counts.get('transients_removed', 0)} transients removed, "
        f"{counts.get('touches', 0)} touches"
    )
    resumed_from = as_str(session.manifest.get("resumed_from"))
    if resumed_from:
        lines.append(f"- Continues session `{resumed_from}` (the previous run was interrupted)")
    lines.append(f"- End: {as_str(session.manifest.get('end_reason'), 'unknown')}")
    lines.append("")
    lines.append("## How to read this bundle")
    lines.append("")
    lines.append(
        f"- The detector kept a screenshot only when the screen changed and settled "
        f"(after {detection.get('settle_ms', 400)} ms of stillness) or while it kept changing "
        f"(one sample per {detection.get('burst_interval_ms', 1000)} ms)."
    )
    lines.append("- `frames/` holds the screenshots named in the timeline; `timeline.jsonl` is the machine-readable form of the list below.")
    if ocr_frames:
        lines.append(f"- {ocr_frames} of {len(states)} states already have OCR text under `ocr/`.")
    else:
        lines.append(
            f"- OCR text is read from `{OCR_DIR}/<frame id>.txt` when present; none of the "
            f"{len(states)} states have text yet, so an agent should add it before using the dataset."
        )
    lines.append("")
    lines.append("## States")
    lines.append("")
    for record in states:
        stamp = as_str(record.get("time")) or f"+{as_int(record.get('t_ms')) / 1000:.1f} s"
        dwell = record.get("dwell_ms")
        stayed = f", stayed {as_int(dwell) / 1000:.1f} s" if as_int(dwell) else ""
        text = session.ocr_text(str(record.get("id")))
        summary = f' — "{text[:120]}"' if text else ""
        lines.append(f"- `{record.get('id')}` at {stamp} (`{record.get('file')}`){stayed}{summary}")
    lines.append("")
    lines.append("## Actions and transitions")
    lines.append("")
    if transitions:
        lines.append(
            "A touch that changed the screen, from the state it was performed on to the state that "
            "followed. Where several touches happened before the screen settled again, the last one "
            "is the one shown here; every touch is in the timeline."
        )
        lines.append("")
        for (from_id, gesture, x, y), entry in sorted(
            transitions.items(), key=lambda item: (-int(item[1]["count"]), item[0][0])
        ):
            repeats = f", seen {entry['count']} times" if int(entry["count"]) > 1 else ""
            lines.append(
                f"- On `{from_id}`, {gesture.replace('_', ' ')} at ({x} %, {y} %) -> `{entry['to']}`"
                f" (`{state_by_id.get(str(entry['to']), {}).get('file', '?')}`){repeats}"
            )
    else:
        lines.append("No touch had a visible effect in this session.")
    lines.append("")
    if returns:
        lines.append("## Returns")
        lines.append("")
        for record in returns:
            lines.append(
                f"- At {as_str(record.get('time')) or as_int(record.get('t_ms'))}: back on "
                f"`{as_str(record.get('same_as'))}` after {as_int(record.get('away_ms')) / 1000:.1f} s away"
            )
        lines.append("")
    if gaps:
        lines.append("## Holes in the recording")
        lines.append("")
        for record in gaps:
            lines.append(
                f"- Capture gap of {as_int(record.get('duration_ms')) / 1000:.1f} s at "
                f"{as_str(record.get('time')) or as_int(record.get('t_ms'))}: "
                f"{as_str(record.get('reason')) or 'stream interrupted'}"
            )
        lines.append("")
    lines.append("## Using this with an agent")
    lines.append("")
    lines.append(
        "1. Read `manifest.json` for the facts, `timeline.jsonl` for the sequence, and the frames "
        "named there for what was on screen."
    )
    lines.append(
        f"2. Fill `{OCR_DIR}/<frame id>.txt` for every state whose text matters; the dataset export "
        "includes it automatically."
    )
    lines.append(
        "3. Rebuild the procedure from the actions and transitions above; repeated transitions are "
        "the loops, single transitions are the one-off steps."
    )
    lines.append("")
    return "\n".join(lines)


# ------------------------------------------------------------------ zip upload


def unpack_session_zip(root: Path, payload: bytes | Path, replace: bool = False) -> tuple[str, dict]:
    """Validate and unpack one session zip atomically.

    The archive may arrive as bytes or as a path to a file on disk; the path
    form keeps large uploads out of memory. The archive must contain a
    ``manifest.json`` either at the top level or inside exactly one directory,
    and every other entry must live under that same root, so an archive can
    never scatter files outside the session or escape the store with ``..``
    tricks.
    """
    try:
        archive = zipfile.ZipFile(payload if isinstance(payload, Path) else io.BytesIO(payload))
    except zipfile.BadZipFile as error:
        raise ValueError(f"not a zip archive: {error}") from None
    names = archive.namelist()
    if not names:
        raise ValueError("the archive is empty")
    for name in names:
        parts = [part for part in name.split("/") if part]
        if not parts or not safe_bundle_parts(parts):
            raise ValueError(f"unsafe entry name in the archive: {name!r}")
        if name.endswith("/"):
            continue
    manifest_name = next(
        (name for name in names if name.rstrip("/") == "manifest.json"),
        None,
    )
    if manifest_name is None:
        prefix = {name.split("/")[0] for name in names if "/" in name}
        if len(prefix) == 1:
            candidate = f"{next(iter(prefix))}/manifest.json"
            manifest_name = candidate if candidate in names else None
    if manifest_name is None:
        raise ValueError("the archive has no manifest.json at the top or in a single folder")
    prefix = manifest_name[: -len("manifest.json")]
    outside = [name for name in names if not name.startswith(prefix)]
    if outside:
        raise ValueError(f"the archive mixes sessions: {outside[0]!r} is outside {prefix!r}")
    try:
        manifest = json.loads(archive.read(manifest_name).decode("utf-8"))
    except (zipfile.BadZipFile, zlib.error, EOFError) as error:
        # The manifest entry itself can carry a broken stream; that is a
        # client error exactly like a corrupt frame entry.
        raise ValueError(f"corrupt entry {manifest_name!r} in the archive: {error}") from None
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError(f"manifest.json is not readable: {error}") from None
    if not isinstance(manifest, dict) or not manifest.get("session_id"):
        raise ValueError("manifest.json does not name a session")
    session_id = str(manifest["session_id"])
    if not SAFE_PART.match(session_id):
        raise ValueError(f"session id {session_id!r} is not a safe folder name")
    target = root / session_id
    if target.exists() and not replace:
        raise ValueError(f"session {session_id} already exists; upload again with replace to overwrite it")
    staging = root / f".{session_id}.uploading.{os.getpid()}.{threading.get_ident()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    # The old session is only touched after the new one is completely on disk:
    # a corrupt frame or a full disk must leave the original exactly as it was.
    backup = root / f".{session_id}.previous"
    unpacked_bytes = 0
    try:
        for name in names:
            clean = name[len(prefix):] if prefix else name
            if not clean or name.endswith("/"):
                continue
            parts = [part for part in clean.split("/") if part]
            if not safe_bundle_parts(parts):
                raise ValueError(f"unsafe path inside the archive: {name!r}")
            destination = staging.joinpath(*parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                with archive.open(name) as source, open(destination, "wb") as handle:
                    shutil.copyfileobj(source, handle)
                    # The copy counts as received only once it is on the
                    # storage: the phone deletes its own copy on the 201,
                    # so a power cut must not leave a torn file behind.
                    handle.flush()
                    os.fsync(handle.fileno())
                    unpacked_bytes += handle.tell()
            except (zipfile.BadZipFile, zlib.error, EOFError) as error:
                # A corrupt entry - a bad CRC, a broken deflate stream or a
                # truncated one - is a client error, and it must be reported,
                # not crash the request.
                raise ValueError(f"corrupt entry {name!r} in the archive: {error}") from None
            if unpacked_bytes > UNPACKED_LIMIT_BYTES:
                raise ValueError(
                    f"the bundle unpacks to more than {UNPACKED_LIMIT_BYTES // (1024 ** 3)} GB; "
                    "that is far beyond what a screen timeline session produces"
                )
        if not (staging / "manifest.json").is_file():
            raise ValueError("the unpacked session has no manifest.json")
        staging_fd = os.open(str(staging), os.O_RDONLY)
        try:
            os.fsync(staging_fd)
        finally:
            os.close(staging_fd)
        if backup.exists():
            shutil.rmtree(backup)
        if target.exists():
            os.replace(target, backup)
        try:
            os.replace(staging, target)
        except OSError:
            if backup.exists() and not target.exists():
                os.replace(backup, target)
            raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if backup.exists() and target.exists():
            shutil.rmtree(backup, ignore_errors=True)
    directory_fs = os.open(str(root), os.O_RDONLY)
    try:
        os.fsync(directory_fs)
    finally:
        os.close(directory_fs)
    return session_id, manifest


# ----------------------------------------------------------------------- server


PAGE_STYLE = """
:root { color-scheme: light dark; }
* { box-sizing: border-box; }
body { font: 15px/1.5 system-ui, sans-serif; margin: 0; background: Canvas; color: CanvasText; }
header { padding: 12px 20px; border-bottom: 1px solid color-mix(in srgb, CanvasText 15%, transparent); display: flex; gap: 16px; align-items: baseline; }
header h1 { font-size: 18px; margin: 0; }
header nav a { margin-right: 12px; }
main { padding: 16px 20px; max-width: 1100px; margin: 0 auto; }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; padding: 6px 10px; border-bottom: 1px solid color-mix(in srgb, CanvasText 12%, transparent); vertical-align: top; }
th { font-weight: 600; }
a { color: LinkText; }
.muted { opacity: 0.65; }
.badge { display: inline-block; padding: 1px 8px; border-radius: 10px; border: 1px solid color-mix(in srgb, CanvasText 30%, transparent); font-size: 12px; }
.badge.warn { border-color: #d97706; color: #d97706; }
.badge.ok { border-color: #059669; color: #059669; }
.badge.stop { border-color: #dc2626; color: #dc2626; }
.record { border-left: 3px solid color-mix(in srgb, CanvasText 20%, transparent); padding: 8px 12px; margin: 6px 0; }
.record.state { border-left-color: #2563eb; }
.record.sample { border-left-color: #7c3aed; }
.record.touch { border-left-color: #059669; }
.record.return { border-left-color: #0d9488; }
.record.gap, .record.capture_gap, .record.storage_pause, .record.battery_stop { border-left-color: #d97706; }
.record img { max-width: 320px; max-height: 240px; display: block; margin: 6px 0; border: 1px solid color-mix(in srgb, CanvasText 20%, transparent); }
.toolbar { position: sticky; top: 0; background: Canvas; padding: 8px 0; display: flex; gap: 12px; flex-wrap: wrap; align-items: center; border-bottom: 1px solid color-mix(in srgb, CanvasText 12%, transparent); z-index: 2; }
kbd { border: 1px solid color-mix(in srgb, CanvasText 40%, transparent); border-radius: 4px; padding: 0 5px; font-size: 12px; }
.filters label { margin-right: 10px; }
pre { overflow-x: auto; }
footer { padding: 16px 20px; color: color-mix(in srgb, CanvasText 60%, transparent); }
"""


def _escape(text: object) -> str:
    """Escape for both element text and quoted attributes, single quotes too.

    Bundle metadata is untrusted: a crafted manifest may carry quotes, angle
    brackets and event-handler fragments in any string field.
    """
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def _page(title: str, body: str) -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{_escape(title)}</title><style>{PAGE_STYLE}</style></head>"
        f"<body>{body}</body></html>"
    )


def _session_rows(sessions: list[Session]) -> str:
    rows = []
    for session in sessions:
        manifest = session.manifest
        counts = as_dict(manifest.get("counts"))
        reason = str(manifest.get("end_reason", "unknown"))
        complete = bool(manifest.get("complete"))
        # A session that wrote its own ending is finished, whatever the
        # reason was: a battery stop is a clean stop, not a crash. A source
        # file that ended early is finished but incomplete, so it warns.
        badge_class = (
            "ok" if complete and reason != "decoder_stopped_early"
            else ("warn" if reason in ("interrupted", "decoder_stopped_early") else "stop")
        )
        duration = session.duration_ms / 1000
        ocr_dir = session.directory / OCR_DIR
        ocr_count = len(list(ocr_dir.glob("*.txt"))) if ocr_dir.is_dir() else 0
        states = as_int(counts.get("state_frames"))
        samples = as_int(counts.get("sample_frames"))
        rows.append(
            "<tr>"
            f"<td><a href='/session/{quote(session.session_id)}'>{_escape(session.session_id)}</a></td>"
            f"<td>{_escape(manifest.get('source', '?'))}</td>"
            f"<td>{duration:.0f} s</td>"
            f"<td>{_escape(states)} + {_escape(samples)}</td>"
            f"<td>{_escape(counts.get('returns', '?'))}</td>"
            f"<td>{_escape(counts.get('transients_removed', '?'))}</td>"
            f"<td>{_escape(counts.get('touches', '?'))}</td>"
            f"<td>{ocr_count}</td>"
            f"<td><span class='badge {badge_class}'>{_escape(reason)}</span></td>"
            "</tr>"
        )
    body = "".join(rows) or "<tr><td colspan='9' class='muted'>No sessions here yet.</td></tr>"
    return (
        "<table><thead><tr><th>Session</th><th>Source</th><th>Length</th><th>States+Samples</th>"
        "<th>Returns</th><th>Transients</th><th>Touches</th><th>OCR files</th><th>End</th></tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def _library_page(sessions: list[Session], root: Path) -> str:
    body = [
        "<header><h1>Screen timeline</h1>"
        f"<span class='muted'>{_escape(str(root))}</span></header><main>",
        _session_rows(sessions),
        "<h2>Upload a session zip</h2>",
        "<form id='upload' action='/upload' method='post' enctype='multipart/form-data'>"
        "<input type='file' name='session' accept='.zip' required> "
        "<label><input type='checkbox' name='replace' value='1'> replace existing</label> "
        "<button type='submit'>Upload</button></form>"
        "<p class='muted'>Scripts can also <code>PUT</code> the zip to <code>/upload</code> with the bearer token.</p>",
        "<h2>Exports</h2>",
        "<p>Per session: <code>/api/session/&lt;id&gt;/dataset</code> (JSONL, includes OCR text from "
        "<code>ocr/&lt;frame id&gt;.txt</code>) and <code>/api/session/&lt;id&gt;/skill</code> "
        "(the procedure as markdown). The <a href='/help'>help page</a> documents both.</p>",
        "</main>",
    ]
    return _page("Screen timeline", "".join(body))


def _help_page() -> str:
    body = [
        "<header><h1>How the exports work</h1></header><main>",
        "<h2>Dataset export</h2>",
        "<p><code>GET /api/session/&lt;id&gt;/dataset</code> returns JSONL with one object per frame, "
        "return and touch of the session. Frame objects carry <code>file</code> (a URL that works on "
        "this server), <code>t_ms</code>, <code>class</code> (state or sample), the change that "
        "triggered it, and <code>ocr</code>: the text from <code>ocr/&lt;frame id&gt;.txt</code> in the "
        "session folder, or null. An agent fills that folder frame by frame; the export picks the text "
        "up without any further configuration.</p>",
        "<h2>Skill export</h2>",
        "<p><code>GET /api/session/&lt;id&gt;/skill</code> returns a markdown procedure reconstructed "
        "from the timeline: states are the screenshots the recorder kept, actions are touches that "
        "changed the screen, transitions say which state each action led to and how often it was seen. "
        "Repeated transitions are the loops. The document is self-contained: it references only files "
        "inside the bundle.</p>",
        "<h2>OCR convention</h2>",
        "<p>Create <code>&lt;session&gt;/ocr/f000001.txt</code> (frame ids come from the timeline) with "
        "the text visible on that screenshot. Plain UTF-8, one file per frame. Everything that reads "
        "the bundle - the dataset export, the skill export, any agent - sees it.</p>",
        "<h2>Uploading</h2>",
        "<p>The zip must contain one session: a <code>manifest.json</code> at the top or inside a "
        "single folder, and nothing outside it. Browser upload posts a file field; scripts can "
        "<code>PUT</code> the raw zip to <code>/upload</code> with the bearer token and an optional "
        "<code>X-Replace: 1</code> header to overwrite an existing session.</p>",
        "</main>",
    ]
    return _page("Help", "".join(body))


def _viewer_page(session: Session) -> str:
    timeline = session.timeline()
    manifest = session.manifest
    counts = as_dict(manifest.get("counts"))
    payload = json.dumps(
        {
            "session": session.session_id,
            "manifest": manifest,
            "timeline": timeline,
        },
        ensure_ascii=False,
    ).replace("</", "<\\/")
    body = [
        "<header><h1>",
        f"<a href='/'>Sessions</a> / {_escape(session.session_id)}",
        "</h1></header><main>",
        "<div class='toolbar filters' id='filters'>",
        "<label><input type='checkbox' data-kind='frame' data-class='state' checked> states</label>",
        "<label><input type='checkbox' data-kind='frame' data-class='sample' checked> samples</label>",
        "<label><input type='checkbox' data-kind='touch' checked> touches</label>",
        "<label><input type='checkbox' data-kind='return' checked> returns</label>",
        "<label><input type='checkbox' data-kind='capture_gap' checked> gaps</label>",
        "<label><input type='checkbox' data-kind='storage_pause' checked> pauses</label>",
        "<label><input type='checkbox' data-kind='transient_removed' checked> removed transients</label>",
        "<label><input type='checkbox' data-kind='battery_stop' checked> battery stop</label>",
        "<span class='muted'><kbd>j</kbd>/<kbd>k</kbd> or <kbd>&darr;</kbd>/<kbd>&uarr;</kbd> step through frames</span>",
        "</div>",
        f"<p class='muted'>{_escape(counts.get('frames', '?'))} frames ({_escape(counts.get('state_frames', '?'))} states, "
        f"{_escape(counts.get('sample_frames', '?'))} samples), {_escape(counts.get('touches', '?'))} touches, "
        f"end: {_escape(manifest.get('end_reason', '?'))}. "
        f"<a href='/api/session/{quote(session.session_id)}'>JSON</a>, "
        f"<a href='/api/session/{quote(session.session_id)}/dataset'>dataset JSONL</a>, "
        f"<a href='/api/session/{quote(session.session_id)}/skill'>skill.md</a></p>",
        f"<div id='timeline' data-payload=\"{_escape(payload)}\"></div>",
        "<script>",
        "const data = JSON.parse(document.getElementById('timeline').dataset.payload);",
        "const esc = s => String(s ?? '').replace(/[&<>\\\"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;'}[c]));",
        "const num = v => { const n = Number(v); return Number.isFinite(n) ? n : 0; };",
        "const fmt = ms => { const s = Math.floor(num(ms) / 1000); return String(Math.floor(s / 60)).padStart(2, '0') + ':' + String(s % 60).padStart(2, '0') + '.' + String(num(ms) % 1000).padStart(3, '0'); };",
        "const frameUrl = r => '/file/' + encodeURIComponent(data.session) + '/' + r.file.split('/').map(encodeURIComponent).join('/');",
        "function render() {",
        "  const enabled = new Map();",
        "  document.querySelectorAll('#filters input').forEach(box => {",
        "    const key = box.dataset.class ? box.dataset.kind + ':' + box.dataset.class : box.dataset.kind;",
        "    enabled.set(key, box.checked);",
        "  });",
        "  const root = document.getElementById('timeline'); root.innerHTML = '';",
        "  for (const r of data.timeline) {",
        "    const cls = r.type === 'frame' ? r.class : r.type;",
        "    if (enabled.get(r.type === 'frame' ? r.type + ':' + r.class : r.type) === false) continue;",
        "    const div = document.createElement('div'); div.className = 'record ' + esc(cls); div.dataset.t = num(r.t_ms);",
        "    let html = '<span class=\"muted\">' + fmt(r.t_ms) + '</span> ';",
        "    if (r.type === 'frame') {",
        "      html += '<strong>' + esc(r.class) + '</strong> <code>' + esc(r.id) + '</code> ' + (r.change_pct == null ? '' : num(r.change_pct).toFixed(2) + '% changed');",
        "      if (r.file) html += '<img loading=\"lazy\" src=\"' + frameUrl(r) + '\" alt=\"' + esc(r.id) + '\">';",
        "      else html += '<span class=\"muted\">no file in this bundle</span>';",
        "      if (r.dwell_ms != null) html += '<span class=\"muted\">stayed ' + fmt(r.dwell_ms) + '</span>';",
        "    } else if (r.type === 'touch') {",
        "      html += '<strong>' + esc(r.gesture) + '</strong> at (' + Math.round(num(r.x) * 100) + '%, ' + Math.round(num(r.y) * 100) + '%), ' + num(r.duration_ms) + ' ms, ' + esc(r.effect);",
        "    } else if (r.type === 'return') {",
        "      html += '<strong>return</strong> to <code>' + esc(r.same_as) + '</code> after ' + fmt(r.away_ms);",
        "    } else if (r.type === 'capture_gap') {",
        "      html += '<strong>capture gap</strong> ' + fmt(r.duration_ms) + (r.reason ? ' — ' + esc(r.reason) : '');",
        "    } else if (r.type === 'storage_pause') {",
        "      html += '<strong>storage pause</strong> ' + fmt(r.duration_ms) + ', ' + num(r.frames_not_stored) + ' frames not stored';",
        "    } else if (r.type === 'transient_removed') {",
        "      html += '<strong>removed transient</strong> (' + esc(r.kind) + '), ' + num(r.frames_removed) + ' frame(s) gone';",
        "    } else if (r.type === 'battery_stop') {",
        "      html += '<strong>battery stop</strong>' + (r.percent != null ? ' at ' + num(r.percent) + '%' : '');",
        "    } else if (r.type === 'activity') {",
        "      html += '<strong>activity</strong> ' + fmt(r.duration_ms) + ' without new content';",
        "    } else { html += '<strong>' + esc(r.type) + '</strong>'; }",
        "    div.innerHTML = html; root.appendChild(div);",
        "  }",
        "  current = -1; step(1);",
        "}",
        "let frames = [], current = -1;",
        "function collect() { frames = [...document.querySelectorAll('.record.state, .record.sample')]; }",
        "function step(delta) { collect(); if (!frames.length) return; current = Math.min(frames.length - 1, Math.max(0, current + delta)); frames[current].scrollIntoView({ block: 'center' }); }",
        "document.addEventListener('keydown', e => {",
        "  if (e.key === 'j' || e.key === 'ArrowDown') { e.preventDefault(); step(1); }",
        "  if (e.key === 'k' || e.key === 'ArrowUp') { e.preventDefault(); step(-1); }",
        "});",
        "document.querySelectorAll('#filters input').forEach(box => box.addEventListener('change', render));",
        "render();",
        "</script>",
        "</main>",
        "<footer><a href='/help'>How the exports work</a></footer>",
    ]
    return _page(f"Session {session.session_id}", "".join(body))


class Dashboard(BaseHTTPRequestHandler):
    server_version = "screen-timeline-dashboard/1"
    protocol_version = "HTTP/1.1"
    root: Path = Path(".")
    token: str = ""
    max_bytes: int = DEFAULT_MAX_BYTES
    quiet: bool = False
    _earn_cookie: bool = False
    _log_lock = threading.Lock()

    def log_message(self, format: str, *args: object) -> None:  # noqa: D102 - http.server contract
        if not self.quiet:
            with self._log_lock:
                sys.stderr.write("%s %s\n" % (self.log_date_time_string(), format % args))

    # ---- plumbing

    def _send(self, status: int, body: bytes, content_type: str, close: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: dict, close: bool = False) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json", close)

    def _html(self, status: int, page: str, cookie: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page.encode("utf-8"))))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        if self.command != "HEAD":
            # A HEAD answer carries the declared length and nothing else;
            # a body would be parsed as the next request's status line on
            # a keep-alive connection.
            self.wfile.write(page.encode("utf-8"))

    def _authorized(self) -> bool:
        """Bearer token, the session cookie, or a ?token= that earns the cookie."""
        self._earn_cookie = False
        supplied = self.headers.get("Authorization", "")
        token = supplied[7:] if supplied.startswith("Bearer ") else ""
        if hmac.compare_digest(token.encode("utf-8"), self.token.encode("utf-8")):
            return True
        cookie = self.headers.get("Cookie", "")
        match = re.search(r"(?:^|;\s*)screen_timeline_token=([^;]+)", cookie)
        if match and hmac.compare_digest(match.group(1).encode("utf-8"), self.token.encode("utf-8")):
            return True
        query = urlsplit(self.path).query
        offered = next((part[6:] for part in query.split("&") if part.startswith("token=")), "")
        if offered and hmac.compare_digest(offered.encode("utf-8"), self.token.encode("utf-8")):
            self._earn_cookie = True
            return True
        return False

    def _cookie(self) -> str | None:
        if not self._earn_cookie:
            return None
        return f"screen_timeline_token={self.token}; Path=/; HttpOnly; SameSite=Strict"

    # ---- routes

    def do_GET(self) -> None:  # noqa: N802 - name required by http.server
        self._route("GET")

    def do_HEAD(self) -> None:  # noqa: N802 - name required by http.server
        self._route("HEAD")

    def do_POST(self) -> None:  # noqa: N802 - name required by http.server
        self._route("POST")

    def do_PUT(self) -> None:  # noqa: N802 - name required by http.server
        self._route("PUT")

    def _route(self, method: str) -> None:
        if not self._authorized():
            if method in ("GET", "HEAD"):
                self._html(
                    401,
                    _page("Sign in", "<main><h1>Token required</h1>"
                                      "<p>Open this page with <code>?token=your-token</code>.</p></main>"),
                )
            else:
                self._json(401, {"ok": False, "error": "missing or wrong token"}, close=True)
            return
        path = urlsplit(self.path).path.rstrip("/") or "/"
        try:
            if method in ("GET", "HEAD"):
                self._get(path)
            else:
                self._upload()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _get(self, path: str) -> None:
        if path == "/":
            self._html(200, _library_page(load_sessions(self.root), self.root), self._cookie())
            return
        if path == "/help":
            self._html(200, _help_page(), self._cookie())
            return
        parts = [unquote(part) for part in path.split("/") if part]
        if path == "/api/sessions":
            sessions = [
                {"session_id": s.session_id, **{k: v for k, v in s.manifest.items() if k != "detection"}}
                for s in load_sessions(self.root)
            ]
            self._json(200, {"ok": True, "sessions": sessions}, close=True)
            return
        if len(parts) >= 3 and parts[0] == "api" and parts[1] == "session":
            session = find_session(self.root, parts[2])
            if session is None:
                self._json(404, {"ok": False, "error": "no such session"}, close=True)
                return
            tail = parts[3:]
            if tail == []:
                self._json(
                    200,
                    {"ok": True, "manifest": session.manifest, "timeline": session.timeline()},
                    close=True,
                )
                return
            if tail == ["dataset"]:
                self._send(
                    200, dataset_jsonl(session).encode("utf-8"), "application/x-ndjson", close=True
                )
                return
            if tail == ["skill"]:
                self._send(
                    200, skill_document(session).encode("utf-8"), "text/markdown; charset=utf-8", close=True
                )
                return
            self._json(404, {"ok": False, "error": "not found"}, close=True)
            return
        if len(parts) >= 2 and parts[0] == "session" and len(parts) == 2:
            session = find_session(self.root, parts[1])
            if session is None:
                self._html(404, _page("Not found", "<main><p>No such session.</p></main>"))
                return
            self._html(200, _viewer_page(session), self._cookie())
            return
        if len(parts) >= 3 and parts[0] == "file":
            self._serve_file(parts[1], parts[2:])
            return
        self._json(404, {"ok": False, "error": "not found"}, close=True)

    def _serve_file(self, session_id: str, rel_parts: list[str]) -> None:
        """Serve a file from inside one session folder, and nothing outside it."""
        if not SAFE_PART.match(session_id) or not safe_bundle_parts(rel_parts):
            self._json(400, {"ok": False, "error": "unsafe path"}, close=True)
            return
        session = find_session(self.root, session_id)
        if session is None:
            self._json(404, {"ok": False, "error": "no such session"}, close=True)
            return
        target = session.directory.joinpath(*rel_parts)
        try:
            resolved = target.resolve()
            resolved.relative_to(session.directory.resolve())
        except (OSError, ValueError):
            self._json(400, {"ok": False, "error": "unsafe path"}, close=True)
            return
        if not resolved.is_file():
            self._json(404, {"ok": False, "error": "not found"}, close=True)
            return
        content_type = "application/octet-stream"
        if resolved.suffix in (".jpg", ".jpeg"):
            content_type = "image/jpeg"
        elif resolved.suffix == ".webp":
            content_type = "image/webp"
        elif resolved.suffix == ".png":
            content_type = "image/png"
        elif resolved.suffix == ".txt" or resolved.name in ("README.md", "TIMELINE.md", "manifest.json"):
            content_type = "text/plain; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        # The size comes from the open file, not from an earlier stat: a
        # replace upload can swap the session in between, and a declared
        # length that disagrees with the body breaks the transfer.
        with open(resolved, "rb") as handle:
            self.send_header("Content-Length", str(os.fstat(handle.fileno()).st_size))
            self.end_headers()
            if self.command != "HEAD":
                shutil.copyfileobj(handle, self.wfile)

    # ---- upload

    def _upload(self) -> None:
        length_header = self.headers.get("Content-Length", "")
        if not length_header.isdigit():
            self._json(411, {"ok": False, "error": "Content-Length is required"}, close=True)
            return
        length = int(length_header)
        if length > self.max_bytes:
            self._json(413, {"ok": False, "error": f"larger than the limit of {self.max_bytes} bytes"}, close=True)
            return
        content_type = self.headers.get("Content-Type", "")
        query = parse_qs(urlsplit(self.path).query)
        replace = self.headers.get("X-Replace", "") == "1" or query.get("replace") == ["1"]
        handle = tempfile.NamedTemporaryFile(prefix="screen-timeline-upload-", suffix=".bin", delete=False)
        upload_path = Path(handle.name)
        try:
            with handle:
                written = self._stream_body(handle, length)
            if written is None:
                self._json(400, {"ok": False, "error": "the upload ended early"}, close=True)
                return
            if content_type.startswith("multipart/form-data"):
                parsed = self._multipart_from_file(upload_path, content_type)
                if parsed is None:
                    self._json(400, {"ok": False, "error": "no file part in the form"}, close=True)
                    return
                archive_path, form_replace = parsed
                replace = replace or form_replace
            else:
                archive_path = upload_path
            digest = _sha256_of(archive_path)
            try:
                session_id, _manifest = unpack_session_zip(self.root, archive_path, replace)
            except ValueError as error:
                self._json(422, {"ok": False, "error": str(error), "sha256": digest}, close=True)
                return
            except OSError as error:
                # A full disk or a failing storage layer is a server
                # condition, not a broken archive: answer instead of
                # dropping the connection with a traceback in the log.
                self._json(500, {"ok": False, "error": f"could not store the session: {error}"}, close=True)
                return
            self._json(
                201, {"ok": True, "session_id": session_id, "bytes": archive_path.stat().st_size, "sha256": digest},
                close=True,
            )
        finally:
            try:
                upload_path.unlink()
            except OSError:
                pass
            part = upload_path.with_name(upload_path.name + ".part")
            try:
                part.unlink()
            except OSError:
                pass

    def _multipart_from_file(self, body_path: Path, content_type: str) -> tuple[Path, bool] | None:
        """Cut the uploaded file part out of the on-disk form body.

        The whole body never passes through memory: boundaries are found by
        scanning the file, and the file part is streamed in chunks into its
        own temporary file, which then feeds the unpacker. The replace
        checkbox is read from its own form field, because the form has no
        query string and browsers set no headers.
        """
        match = re.search(r'boundary="?([^";]+)"?', content_type)
        if not match:
            return None
        boundary = ("--" + match.group(1)).encode("utf-8")
        size = body_path.stat().st_size
        part_path: Path | None = None
        replace = False
        with open(body_path, "rb") as body:
            if size < len(boundary):
                return None
            if body.read(len(boundary)) != boundary:
                return None
            cursor = len(boundary)
            while cursor < size:
                header_end = _find_in_file(body, b"\r\n\r\n", cursor, limit=65536)
                if header_end is None:
                    break
                body.seek(cursor)
                header_text = body.read(header_end - cursor).decode("utf-8", "replace")
                content_start = header_end + 4
                boundary_at = _find_in_file(body, boundary, content_start)
                if boundary_at is None:
                    break
                # The CRLF in front of the next boundary is framing, not data.
                content_end = boundary_at - 2 if boundary_at >= content_start + 2 else content_start
                name_match = re.search(r'name="([^"]+)"', header_text)
                name = name_match.group(1) if name_match else ""
                if name == "session" or "filename=" in header_text:
                    if content_end > content_start:
                        part_path = body_path.with_name(body_path.name + ".part")
                        with open(part_path, "wb") as out:
                            _stream_file_range(body, content_start, content_end, out)
                elif name == "replace":
                    body.seek(content_start)
                    replace = body.read(max(0, content_end - content_start)).strip() == b"1"
                body.seek(boundary_at + len(boundary))
                trailing = body.read(2)
                cursor = boundary_at + len(boundary) + len(trailing)
                if trailing == b"--":
                    break
        if part_path is None:
            return None
        return part_path, replace

    def _stream_body(self, handle: BinaryIO, length: int) -> int | None:
        """Copy the request body to ``handle``; None when it ended early."""
        remaining = length
        while remaining > 0:
            block = self.rfile.read(min(remaining, 1 << 20))
            if not block:
                return None
            handle.write(block)
            remaining -= len(block)
        handle.flush()
        os.fsync(handle.fileno())
        return length

def _find_in_file(handle: BinaryIO, needle: bytes, start: int, limit: int | None = None) -> int | None:
    """Absolute offset of ``needle`` at or after ``start``, read in chunks.

    ``limit`` bounds how far past ``start`` the search may run, for headers
    whose length an attacker controls.
    """
    handle.seek(start)
    window = b""
    base = start
    while True:
        block = handle.read(1 << 20)
        if not block:
            return None
        window += block
        index = window.find(needle)
        if index >= 0:
            return base + index
        if limit is not None and len(window) > limit:
            return None
        keep = max(0, len(window) - (len(needle) - 1))
        base += keep
        window = window[keep:]


def _stream_file_range(handle: BinaryIO, start: int, end: int, out: BinaryIO) -> int:
    """Copy file[start:end] to ``out`` in chunks; returns the bytes copied."""
    handle.seek(start)
    remaining = end - start
    total = 0
    while remaining > 0:
        block = handle.read(min(remaining, 1 << 20))
        if not block:
            break
        out.write(block)
        total += len(block)
        remaining -= len(block)
    return total


def clean_upload_litter(root: Path, max_age_s: float = 3600.0) -> int:
    """Remove staging and backup folders that a crashed upload left behind.

    A `.uploading` folder holds a half-arrived session and a `.previous`
    folder holds the displaced original of an interrupted replacement; both
    carry a manifest, so the second would even show up in the library as a
    duplicate. They are only meaningful while an upload is running, so
    anything older than an hour at startup is litter.
    """
    import time

    removed = 0
    cutoff = time.time() - max_age_s
    try:
        entries = list(root.iterdir())
    except OSError:
        return removed
    for entry in entries:
        name = entry.name
        if not entry.is_dir() or not (name.startswith(".") and (".uploading" in name or name.endswith(".previous"))):
            continue
        try:
            if name.endswith(".previous"):
                # The backup is the displaced original of a replacement. If
                # the replacement was never committed, the backup is the only
                # intact copy, so it comes back instead of being swept away -
                # a rename does not refresh the folder's mtime, so age alone
                # would erase a recoverable session here.
                target = root / name[1 : -len(".previous")]
                if not target.exists():
                    os.replace(entry, target)
                    removed += 1
                    continue
            if entry.stat().st_mtime > cutoff:
                continue
            shutil.rmtree(entry)
            removed += 1
        except OSError:
            continue
    return removed


def make_server(directory: Path, host: str, port: int, token: str, max_bytes: int = DEFAULT_MAX_BYTES,
                cert: str = "", key: str = "", quiet: bool = False) -> ThreadingHTTPServer:
    directory.mkdir(parents=True, exist_ok=True)
    clean_upload_litter(directory)
    handler = type("ConfiguredDashboard", (Dashboard,), {
        "root": directory.resolve(), "token": token, "max_bytes": max_bytes, "quiet": quiet,
    })
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key or None)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    return server


def read_token(args: argparse.Namespace) -> str:
    if args.token:
        return args.token
    if args.token_file:
        try:
            token = Path(args.token_file).read_text(encoding="utf-8").strip()
        except OSError as error:
            print(f"cannot read the token file: {error}", file=sys.stderr)
            raise SystemExit(2) from None
        if token:
            return token
    print("a token of at least 16 characters is required (--token or --token-file)", file=sys.stderr)
    raise SystemExit(2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Browse and export screen timeline sessions.")
    parser.add_argument("--dir", required=True, help="folder that holds the session folders")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (default: localhost)")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--token", default="", help="shared token (otherwise --token-file)")
    parser.add_argument("--token-file", default="", help="file holding the shared token")
    parser.add_argument("--max-mb", type=int, default=DEFAULT_MAX_BYTES // (1024 * 1024), help="largest accepted upload")
    parser.add_argument("--cert", default="", help="TLS certificate (PEM) to serve HTTPS")
    parser.add_argument("--key", default="", help="TLS private key (PEM)")
    parser.add_argument("--quiet", action="store_true", help="do not log requests")
    args = parser.parse_args(argv)
    token = read_token(args)
    if len(token) < MIN_TOKEN_LENGTH:
        print(f"the token must be at least {MIN_TOKEN_LENGTH} characters", file=sys.stderr)
        return 2
    server = make_server(
        Path(args.dir).expanduser(), args.host, args.port, token, args.max_mb * 1024 * 1024,
        args.cert, args.key, args.quiet,
    )
    scheme = "https" if args.cert else "http"
    print(f"Serving {Path(args.dir).expanduser().resolve()} on {scheme}://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
