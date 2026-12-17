"""One recording session: frames in, stored files and journal entries out."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config
from .delivery import DeliveryManager
from .detector import (
    TRIGGER_RESIZED,
    ChangeDetector,
    DetectorOutput,
    MotionSpan,
    MotionStart,
    PromoteLast,
    Revisit,
    StateTracker,
    StoreRequest,
    Transient,
)
from .durable import fsync_directory
from .frames import Frame, encode_image, image_extension
from .h264 import now_ms
from .store import Store
from .timeline import Journal, file_digest, iso_time, offset_label, read_journal, write_bundle_docs

log = logging.getLogger("screen_timeline.session")

LEVEL_OK = "ok"
LEVEL_PRESSURE = "pressure"
LEVEL_CRITICAL = "critical"


@dataclass
class SessionStats:
    frames_stored: int = 0
    frames_removed: int = 0
    frames_suppressed: int = 0
    returns: int = 0
    transients: int = 0
    bytes_stored: int = 0
    touches: int = 0


def new_session_id(prefix: str = "") -> str:
    """Local date and time plus a short random suffix, safe as a folder name."""
    import datetime
    import secrets

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{prefix}{stamp}-{secrets.token_hex(2)}"


class SessionWriter:
    """Applies detector decisions: writes frames, queues deliveries, logs events.

    All frame handling happens on the processing thread. Touch events and
    capture gaps arrive from other threads and only append to the journal,
    which is thread-safe.
    """

    def __init__(
        self,
        config: Config,
        store: Store,
        delivery: DeliveryManager,
        session_id: str,
        live: bool,
        origin_ms: int,
    ):
        self.config = config
        self.store = store
        self.delivery = delivery
        self.session_id = session_id
        self.live = live
        self.origin_ms = origin_ms
        self.dir = config.data_dir / session_id
        self.frames_dir = self.dir / "frames"
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.journal = Journal(self.dir)
        self.detector = ChangeDetector(config.detection)
        self.tracker = StateTracker(config.detection, config.hold_ms)
        self.stats = SessionStats()
        self.screen: tuple[int, int] | None = None
        self.last_ts_ms = origin_ms
        self._sequence = 0
        self._last_frame_id: str | None = None
        self._artifact_ids: dict[str, int] = {}
        self._extension = image_extension(config.output.image_format)
        self._level = LEVEL_OK
        self._pause_start: int | None = None
        self._pause_suppressed = 0
        store.create_session(session_id, "live" if live else "import", self.dir, now_ms())

    def begin(self, **facts: Any) -> None:
        detection = self.config.detection
        self.journal.write(
            "session_start",
            self.origin_ms,
            session_id=self.session_id,
            source="live" if self.live else "recorded",
            image_format=self.config.output.image_format,
            detection={
                "settle_ms": detection.settle_ms,
                "burst_interval_ms": detection.burst_interval_ms,
                "min_change_settled": detection.min_change_settled,
                "min_change_burst": detection.min_change_burst,
                "ignore_top": detection.ignore_top,
                "ignore_bottom": detection.ignore_bottom,
                "ignore_regions": detection.ignore_regions,
                "drop_transients": detection.drop_transients,
                "brief_detour_max_ms": detection.brief_detour_max_ms,
                "banner_zone": detection.banner_zone,
                "banner_max_ms": detection.banner_max_ms,
                "tap_effect_ms": detection.tap_effect_ms,
            },
            **facts,
        )

    def set_storage_level(self, level: str, at_ms: int) -> None:
        """React to a change in free space reported by the watchdog."""
        if level == self._level:
            return
        previous, self._level = self._level, level
        log.warning("storage level changed from %s to %s", previous, level)
        self.detector.burst_enabled = level == LEVEL_OK
        if level == LEVEL_CRITICAL:
            self._pause_start = at_ms
            self._pause_suppressed = 0
        elif previous == LEVEL_CRITICAL and self._pause_start is not None:
            self.journal.write(
                "storage_pause", at_ms, start=self._pause_start, suppressed=self._pause_suppressed
            )
            self._pause_start = None
            snapshot = self.detector.snapshot()
            if snapshot is not None:
                self._handle_store(snapshot)

    def tick(self, at_ms: int) -> None:
        self.last_ts_ms = max(self.last_ts_ms, at_ms)
        self._process(self.detector.tick(at_ms))

    def on_frame(self, frame: Frame) -> None:
        self.last_ts_ms = max(self.last_ts_ms, frame.ts_ms)
        if self.screen != (frame.width, frame.height):
            self.screen = (frame.width, frame.height)
        self._process(self.detector.on_frame(frame))

    def _process(self, outputs: list[DetectorOutput]) -> None:
        for output in outputs:
            if isinstance(output, MotionStart):
                self.tracker.note_motion_start(output.ts_ms)
            elif isinstance(output, MotionSpan):
                if output.stored == 0:
                    self.tracker.note_motion_without_change()
                self.journal.write(
                    "motion", output.end_ms, start=output.start_ms, end=output.end_ms,
                    peak=output.peak_change, stored=output.stored,
                )
            elif isinstance(output, StoreRequest):
                self._handle_store(output)
            elif isinstance(output, PromoteLast):
                if self._last_frame_id is not None and self.tracker.promote(self._last_frame_id):
                    self.journal.write("promote", output.ts_ms, id=self._last_frame_id)

    def _caption(self, frame_id: str, request: StoreRequest) -> str:
        ts = request.frame.ts_ms
        parts = [frame_id, offset_label(ts - self.origin_ms)]
        if self.live:
            parts.append(iso_time(ts))
        parts.append("state" if request.trigger != "burst" else "sample")
        if request.trigger not in ("initial", "resized"):
            parts.append(f"{request.change * 100:.3g} % changed")
        return " | ".join(parts)

    def _handle_store(self, request: StoreRequest) -> None:
        ts = request.frame.ts_ms
        if request.trigger == TRIGGER_RESIZED:
            self.tracker.reset()
        assert self.detector.analyzer is not None
        verdict = self.tracker.classify(request, self.detector.analyzer)
        if isinstance(verdict, Revisit):
            self.stats.returns += 1
            self.journal.write("return", ts, same_as=verdict.same_as, away_ms=verdict.away_ms)
            return
        if isinstance(verdict, Transient):
            removed: list[str] = []
            if self.config.detection.drop_transients:
                artifact_ids = [self._artifact_ids.pop(fid) for fid in verdict.drop_ids if fid in self._artifact_ids]
                for path in self.store.drop(artifact_ids):
                    try:
                        path.unlink()
                    except OSError:
                        pass
                removed = verdict.drop_ids
                kept = verdict.kept_ids
            else:
                kept = verdict.drop_ids + verdict.kept_ids
            self.stats.transients += 1
            self.stats.frames_removed += len(removed)
            if removed:
                # The frames that were just deleted no longer represent the
                # disk; the state the screen returned to does.
                self.detector.note_dropped(self.tracker.anchor_small(verdict.same_as))
            self.journal.write(
                "transient", ts, kind=verdict.kind, start=verdict.start_ms, same_as=verdict.same_as,
                box=verdict.box, dropped=removed, kept=kept,
            )
            return
        if self._level == LEVEL_CRITICAL:
            self.stats.frames_suppressed += 1
            self._pause_suppressed += 1
            self._last_frame_id = None
            return
        self._write_frame(request)

    def _write_frame(self, request: StoreRequest) -> None:
        self._sequence += 1
        frame_id = f"f{self._sequence:06d}"
        rel_path = f"frames/{frame_id}{self._extension}"
        target = self.dir / rel_path
        output = self.config.output
        try:
            payload = encode_image(request.frame, output.image_format, output.quality, output.max_width)
            partial = target.with_name(f".{target.name}.partial")
            with open(partial, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(partial, target)
            fsync_directory(target.parent)
        except (OSError, RuntimeError, ValueError) as error:
            log.error("could not store %s: %s", frame_id, error)
            self.stats.frames_suppressed += 1
            return
        held = self.tracker.hold_ms > 0
        artifact_id = self.store.add_artifact(
            self.session_id, "frame", rel_path, len(payload), hashlib.sha256(payload).hexdigest(),
            request.frame.ts_ms, self._caption(frame_id, request), "held",
        )
        self._artifact_ids[frame_id] = artifact_id
        self._last_frame_id = frame_id
        self.tracker.register(request, frame_id)
        self.detector.note_written(request)
        self.stats.frames_stored += 1
        self.stats.bytes_stored += len(payload)
        self.journal.write(
            "frame", request.frame.ts_ms, id=frame_id, file=rel_path, trigger=request.trigger,
            change=request.change, box=request.box, width=request.frame.width,
            height=request.frame.height, bytes=len(payload),
        )
        if not held:
            self._release([frame_id])

    def _release(self, frame_ids: list[str]) -> None:
        artifact_ids = [self._artifact_ids.pop(fid) for fid in frame_ids if fid in self._artifact_ids]
        if artifact_ids:
            self.store.release(artifact_ids, self.delivery.sinks_by_kind())
            self.delivery.notify()

    def release_due(self, at_ms: int) -> None:
        self._release(self.tracker.release_due(at_ms))

    def add_touch(self, gesture: str, down_ms: int, up_ms: int, x: float, y: float, x_end: float, y_end: float) -> None:
        self.stats.touches += 1
        self.journal.write(
            "touch", down_ms, gesture=gesture, down=down_ms, up=up_ms, x=x, y=y, x_end=x_end, y_end=y_end
        )

    def add_capture_gap(self, start_ms: int, end_ms: int, reason: str) -> None:
        self.journal.write("capture_gap", end_ms, start=start_ms, reason=reason)

    def finish(self, end_ms: int, reason: str) -> dict[str, Any]:
        """Close the session and write the bundle documents."""
        end_ms = max(end_ms, self.last_ts_ms)
        self._process(self.detector.flush())
        if self._pause_start is not None:
            self.journal.write("storage_pause", end_ms, start=self._pause_start, suppressed=self._pause_suppressed)
            self._pause_start = None
        self._release(self.tracker.release_all())
        self.journal.write("session_end", end_ms, reason=reason, screen=self._screen_dict())
        self.journal.close()
        return finalize_session(self.config, self.store, self.delivery, self.session_id, self.dir)

    def _screen_dict(self) -> dict[str, int] | None:
        if self.screen is None:
            return None
        return {"width": self.screen[0], "height": self.screen[1]}


_FRAME_FILE = re.compile(r"^f\d{6}\.(jpg|jpeg|webp|png)$")


def _adopt_orphan_frames(config: Config, store: Store, delivery: DeliveryManager, session_id: str, session_dir: Path) -> None:
    """Close the crash windows of the frame write path before the bundle is built.

    A frame is written in three steps: the file lands on the storage, then
    the artifact row is inserted, then the journal event is appended. The
    recorder can be killed between any two of them. Either gap would
    otherwise leave a screenshot that no delivery ever carries and that
    keeps the session folder from ever being pruned, or a queued delivery
    whose file the bundle's timeline never mentions. Both are repaired
    here, against the journal and the artifact table as they stand.
    """
    events = read_journal(session_dir)
    journaled: dict[str, dict[str, Any]] = {
        event["file"]: event for event in events if event["type"] == "frame" and "file" in event
    }
    rows = store.artifact_rel_paths(session_id)
    adopted: list[int] = []

    def register(rel_path: str, captured_ms: int, frame_id: str) -> None:
        path = session_dir / rel_path
        try:
            size, digest = file_digest(path)
        except OSError as error:
            log.warning("could not read orphaned frame %s: %s", path, error)
            return
        adopted.append(
            store.add_artifact(
                session_id, "frame", rel_path, size, digest, captured_ms,
                f"{frame_id} of session {session_id} (recovered)", "held",
            )
        )

    # A row without a journal event: the delivery exists, the timeline does
    # not mention the file yet. The event is rebuilt from the row.
    for event_file, event in journaled.items():
        if event_file in rows:
            continue
        frame_id = Path(event_file).stem
        register(event_file, int(event.get("ts", 0)), frame_id)

    frames_dir = session_dir / "frames"
    if frames_dir.is_dir():
        missing_journal: list[tuple[str, int]] = []
        for path in sorted(frames_dir.iterdir()):
            if not _FRAME_FILE.match(path.name):
                continue
            rel_path = f"frames/{path.name}"
            if rel_path in journaled:
                continue
            try:
                stamp_ms = int(path.stat().st_mtime * 1000)
            except OSError:
                continue
            missing_journal.append((rel_path, stamp_ms))
        if missing_journal:
            journal = Journal(session_dir)
            try:
                for rel_path, stamp_ms in missing_journal:
                    journal.write(
                        "frame", stamp_ms, id=Path(rel_path).stem, file=rel_path,
                        trigger="recovered", change=0.0, box=None, bytes=path_size(session_dir / rel_path),
                    )
                    register(rel_path, stamp_ms, Path(rel_path).stem)
            finally:
                journal.close()

    # Files whose artifact row says dropped: a crash between the queue
    # update and the unlink could strand them on the disk for ever.
    for path in store.dropped_artifact_paths(session_id):
        try:
            path.unlink()
        except OSError:
            pass

    if adopted:
        store.release(adopted, delivery.sinks_by_kind())
        log.warning("recovered %d orphaned frame(s) in session %s", len(adopted), session_id)


def path_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def finalize_session(
    config: Config, store: Store, delivery: DeliveryManager, session_id: str, session_dir: Path
) -> dict[str, Any]:
    """Write the bundle documents and queue them for delivery.

    Also used to recover a session that a crash left without an ending.
    """
    _adopt_orphan_frames(config, store, delivery, session_id, session_dir)
    summary, documents = write_bundle_docs(session_dir, config.detection.tap_effect_ms)
    end_ms = now_ms()
    doc_ids: list[int] = []
    for path in documents:
        size, digest = file_digest(path)
        doc_ids.append(
            store.add_artifact(
                session_id, "doc", path.name, size, digest, end_ms,
                f"{path.name} of session {session_id}", "held",
            )
        )
    store.release(doc_ids, delivery.sinks_by_kind())
    store.finish_session(session_id, end_ms)
    delivery.notify()
    return summary


def recover_sessions(config: Config, store: Store, delivery: DeliveryManager) -> list[tuple[str, str]]:
    """Finish sessions that a previous run left open, for example after a crash.

    Returns (session id, source) pairs so a new recording can link itself to
    the interrupted one it continues.
    """
    recovered: list[tuple[str, str]] = []
    held = store.held_artifacts()
    if held:
        store.release(held, delivery.sinks_by_kind())
    for session_id, source, directory, _started in store.unfinished_sessions():
        session_dir = Path(directory)
        try:
            finalize_session(config, store, delivery, session_id, session_dir)
            recovered.append((session_id, source))
            log.warning("recovered unfinished session %s", session_id)
        except (OSError, ValueError) as error:
            log.error("could not recover session %s: %s", session_id, error)
            store.finish_session(session_id, now_ms())
    return recovered


class Housekeeper:
    """Free-space monitoring and recycling of delivered files."""

    def __init__(self, config: Config, store: Store):
        self.config = config
        self.store = store
        self.free_bytes = 0
        self.total_bytes = 0
        self.recycled = 0

    def level(self) -> str:
        storage = self.config.storage
        try:
            usage = shutil.disk_usage(self.config.data_dir)
        except OSError:
            return LEVEL_OK
        self.free_bytes, self.total_bytes = usage.free, usage.total
        megabyte = 1024 * 1024
        hard = max(storage.hard_free_fraction * usage.total, storage.hard_free_min_mb * megabyte)
        soft = max(storage.soft_free_fraction * usage.total, storage.soft_free_min_mb * megabyte)
        if usage.free < hard:
            return LEVEL_CRITICAL
        if usage.free < soft:
            return LEVEL_PRESSURE
        return LEVEL_OK

    def recycle(self) -> int:
        """Delete local copies of files every destination has confirmed."""
        if self.config.storage.recycle != "auto":
            return 0
        removed = 0
        while True:
            batch = self.store.recyclable()
            if not batch:
                break
            done: list[int] = []
            for artifact_id, path in batch:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError as error:
                    log.warning("could not delete %s: %s", path, error)
                    continue
                done.append(artifact_id)
            self.store.mark_recycled(done)
            removed += len(done)
            if len(done) < len(batch):
                break
        self.recycled += removed
        return removed

    def prune_sessions(self) -> int:
        """Remove folders of finished sessions that were delivered completely.

        Only the recorder's own leftovers are deleted (the internal journal
        and empty folders). A folder that still holds anything else is kept.
        """
        removed = 0
        for _session_id, directory in self.store.finished_without_local():
            session_dir = Path(directory)
            if self.config.data_dir not in session_dir.parents:
                continue
            try:
                frames_dir = session_dir / "frames"
                if frames_dir.is_dir() and not any(frames_dir.iterdir()):
                    frames_dir.rmdir()
                leftovers = [entry.name for entry in session_dir.iterdir()]
                if leftovers == [".journal.jsonl"]:
                    (session_dir / ".journal.jsonl").unlink()
                    leftovers = []
                if not leftovers:
                    session_dir.rmdir()
                    removed += 1
            except OSError:
                continue
        self.store.prune_finished()
        return removed

    def sweep_partials(self, max_age_s: float = 600.0) -> int:
        """Remove temporary files that an interrupted write left behind."""
        import time

        removed = 0
        root = self.config.data_dir
        if not root.exists():
            return 0
        cutoff = time.time() - max_age_s
        for path in root.rglob(".*.partial"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed
