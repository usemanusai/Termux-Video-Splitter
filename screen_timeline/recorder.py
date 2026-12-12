"""The recording daemon and the video importer.

The daemon wires everything together: capture, change detection, the session
writer, delivery workers and the watchdog. It is started detached by the
command line interface, keeps a status file up to date for the menu, and
shuts down in three steps on SIGTERM: stop capturing, write the bundle, then
keep delivering until the queue is empty or stops making progress.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Callable

from . import __version__
from .android import UNLIMITED_RECORDING_SDK, DeviceError, DeviceShell, resolve_serial, screenrecord_command
from .capture import NO_FRAME, CaptureError, FileCapture, FrameQueue, LiveCapture
from .config import Config, state_dir
from .daemon import QUEUE_NAME, TOUCH_MARKER, write_status
from .delivery import DeliveryManager
from .frames import Frame
from .h264 import now_ms
from .session import (
    LEVEL_CRITICAL,
    LEVEL_OK,
    Housekeeper,
    SessionWriter,
    new_session_id,
    recover_sessions,
)
from .sinks import build_sinks
from .store import Store
from .touch import TouchEvent, TouchLogger

log = logging.getLogger("screen_timeline.recorder")

# How long the processing loop may go without a beat before the watchdog
# treats it as hung. The loop wakes many times a second, so this only trips
# on a genuine stall.
STALL_LIMIT_S = 60.0


def _wake_lock(acquire: bool) -> None:
    """Keep Termux awake while recording, when the helper exists."""
    program = "termux-wake-lock" if acquire else "termux-wake-unlock"
    if shutil.which(program) is None:
        return
    try:
        subprocess.run([program], timeout=10, stdin=subprocess.DEVNULL, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        pass


def restore_touch_indicator(shell: DeviceShell | None = None) -> None:
    """Put the 'show touches' setting back if an earlier run changed it."""
    marker = state_dir() / TOUCH_MARKER
    if not marker.exists():
        return
    try:
        method, serial, previous = marker.read_text(encoding="utf-8").split("\n")[:3]
    except (OSError, ValueError):
        marker.unlink(missing_ok=True)
        return
    try:
        target = shell if shell is not None else DeviceShell(method, serial)
        target.set_show_touches(previous if previous in ("0", "1") else "0")
        marker.unlink(missing_ok=True)
    except DeviceError as error:
        log.warning("could not restore the touch indicator setting yet: %s", error)


class Recorder:
    def __init__(self, config: Config, drain_only: bool = False):
        self.config = config
        self.drain_only = drain_only
        self.phase = "starting"
        self.error = ""
        self._stop = threading.Event()
        self._abort = threading.Event()
        self._signals = 0
        self._heartbeat = time.monotonic()
        self._storage_level = LEVEL_OK
        self.store: Store | None = None
        self.delivery: DeliveryManager | None = None
        self.housekeeper: Housekeeper | None = None
        self.session: SessionWriter | None = None
        self.capture: LiveCapture | None = None
        self.touch: TouchLogger | None = None
        self.shell: DeviceShell | None = None
        self.summary: dict[str, Any] | None = None
        self.recovered: list[str] = []
        self._started_ms = now_ms()
        self._watchdog = threading.Thread(target=self._watch, name="watchdog", daemon=True)
        self._watchdog_stop = threading.Event()

    def request_stop(self, *_: Any) -> None:
        self._signals += 1
        self._stop.set()
        if self._signals > 1 or self.phase == "draining":
            self._abort.set()

    def status(self) -> dict[str, Any]:
        status: dict[str, Any] = {
            "version": __version__,
            "pid": os.getpid(),
            "phase": self.phase,
            "error": self.error,
            "started_ms": self._started_ms,
            "updated_ms": now_ms(),
            "method": self.config.capture.method,
            "recovered_sessions": self.recovered,
        }
        session = self.session
        if session is not None:
            status["session_id"] = session.session_id
            status["session_dir"] = str(session.dir)
            status["frames"] = {
                "stored": session.stats.frames_stored,
                "removed_as_transient": session.stats.frames_removed,
                "not_stored_low_space": session.stats.frames_suppressed,
                "returns": session.stats.returns,
                "bytes": session.stats.bytes_stored,
                "seen": session.detector.frames_seen,
            }
        capture = self.capture
        if capture is not None:
            status["capture"] = {
                "state": capture.state,
                "frames_decoded": capture.frames_decoded,
                "restarts": capture.restarts,
                "last_error": capture.last_error,
            }
        touch = self.touch
        if touch is not None:
            status["touch"] = {"state": touch.state, "count": touch.touches}
        housekeeper = self.housekeeper
        if housekeeper is not None:
            status["storage"] = {
                "level": self._storage_level,
                "free_bytes": housekeeper.free_bytes,
                "recycled_files": housekeeper.recycled,
            }
        if self.store is not None and self.delivery is not None:
            queue = self.store.queue_stats()
            blocked = self.delivery.blocked()
            report: dict[str, Any] = {}
            locations: list[str] = []
            for sink in self.delivery.sinks:
                entry = dict(queue.get(sink.name, {"pending": 0, "failed": 0, "last_error": ""}))
                # Counted in memory: finished sessions leave the queue database.
                entry["done"] = self.delivery.delivered[sink.name]
                entry["type"] = sink.type_name
                if sink.name in blocked:
                    entry["blocked"] = blocked[sink.name]
                report[sink.name] = entry
                if session is not None:
                    locations.append(f"{sink.name}: {sink.describe_location(session.session_id)}")
            status["queue"] = report
            status["delivered_to"] = locations
        if self.summary is not None:
            status["summary"] = {
                "duration_ms": self.summary["duration_ms"],
                "counts": self.summary["counts"],
            }
        return status

    def _watch(self) -> None:
        """Watchdog: storage level, recycling, worker health, status file, stall detection."""
        last_sweep = 0.0
        while not self._watchdog_stop.wait(1.0):
            try:
                housekeeper, delivery = self.housekeeper, self.delivery
                if housekeeper is not None:
                    self._storage_level = housekeeper.level()
                    housekeeper.recycle()
                    if time.monotonic() - last_sweep > 60.0:
                        housekeeper.sweep_partials()
                        housekeeper.prune_sessions()
                        last_sweep = time.monotonic()
                if delivery is not None:
                    delivery.ensure_alive()
                write_status(self.status())
            except Exception:  # noqa: BLE001 - the watchdog itself must never die
                log.exception("watchdog pass failed")
            if self.phase == "recording" and time.monotonic() - self._heartbeat > STALL_LIMIT_S:
                # The processing loop is stuck. A hung recorder that still holds
                # the lock is worse than a crash: the next start recovers the
                # session from its journal.
                log.critical("processing stalled for %.0f s, terminating", STALL_LIMIT_S)
                self.phase = "failed"
                self.error = "the recorder stalled and was terminated by its watchdog"
                write_status(self.status())
                os.kill(os.getpid(), signal.SIGKILL)

    def _prepare_device(self) -> tuple[Callable[[], list[str]], float | None, dict[str, Any]]:
        """Connect to the device and build the capture command."""
        capture = self.config.capture
        if capture.method == "command":
            fixed = list(capture.command)
            return lambda: list(fixed), None, {}
        serial = resolve_serial(capture.adb_serial) if capture.method == "adb" else ""
        shell = DeviceShell(capture.method, serial)
        self.shell = shell
        restore_touch_indicator(shell)
        facts = shell.facts()
        unlimited = facts.sdk >= UNLIMITED_RECORDING_SDK
        limit_s = 0 if unlimited else capture.segment_seconds
        rotate_after = None if unlimited else capture.segment_seconds - capture.overlap_ms / 1000.0
        command = screenrecord_command(capture, limit_s)
        if capture.show_touches:
            try:
                previous = shell.get_show_touches()
                marker = state_dir() / TOUCH_MARKER
                marker.write_text(f"{capture.method}\n{serial}\n{previous}\n", encoding="utf-8")
                shell.set_show_touches("1")
            except (DeviceError, OSError) as error:
                log.warning("could not turn on the touch indicator: %s", error)
        device = {"model": facts.model, "release": facts.release, "sdk": facts.sdk, "screen": facts.screen}
        return lambda: shell.argv(command, binary=True), rotate_after, device

    def _reconnect(self, reason: str) -> None:
        """Called by the capture supervisor after a failed segment."""
        shell = self.shell
        if self.config.capture.method == "adb" and shell is not None:
            try:
                serial = resolve_serial(shell.serial)
            except DeviceError as error:
                log.warning("device not reachable: %s", error)
                return
            if serial != shell.serial:
                # Wireless debugging hands out a new port after a reconnect,
                # so the running session and the touch reader have to follow.
                log.warning("device reconnected as %s (was %s)", serial, shell.serial)
                shell.serial = serial

    def _on_touch(self, event: TouchEvent) -> None:
        session = self.session
        if session is not None:
            session.add_touch(event.gesture, event.down_ms, event.up_ms, event.x, event.y, event.x_end, event.y_end)

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)
        directory = state_dir()
        directory.mkdir(parents=True, exist_ok=True)
        write_status(self.status())
        try:
            self.config.data_dir.mkdir(parents=True, exist_ok=True)
            self.store = Store(directory / QUEUE_NAME)
            sinks = build_sinks(self.config.sinks)
            self.delivery = DeliveryManager(self.store, sinks)
            discarded = self.store.remove_unknown_sinks([sink.name for sink in sinks])
            if discarded:
                log.warning("discarded %d queued deliveries for destinations that no longer exist", discarded)
            self.housekeeper = Housekeeper(self.config, self.store)
            self.recovered = recover_sessions(self.config, self.store, self.delivery)
            self.delivery.start()
            self._watchdog.start()
            if self.drain_only:
                restore_touch_indicator()
                self._drain()
                return 0
            return self._record()
        except (DeviceError, CaptureError, OSError, RuntimeError) as error:
            self.phase = "failed"
            self.error = str(error)
            log.error("recorder failed: %s", error)
            return 1
        finally:
            self._shutdown()

    def _record(self) -> int:
        argv_factory, rotate_after, device = self._prepare_device()
        _wake_lock(True)
        frames = FrameQueue(capacity=6, drop_oldest=True)
        capture_config = self.config.capture
        self.capture = LiveCapture(
            argv_factory, frames, capture_config.flush_gap_ms, rotate_after, on_failure=self._reconnect
        )
        origin = now_ms()
        assert self.store is not None and self.delivery is not None
        self.session = SessionWriter(self.config, self.store, self.delivery, new_session_id(), True, origin)
        wants_touch = self.shell is not None and capture_config.log_touch_events
        if wants_touch:
            self.touch = TouchLogger(self.shell, self._on_touch)
            self.touch.start()
        self.session.begin(device=device or None, touch_log="available" if wants_touch else "unavailable")
        self.capture.start()
        self.phase = "recording"
        log.info("recording session %s", self.session.session_id)

        session, capture = self.session, self.capture
        applied_level = LEVEL_OK
        while not self._stop.is_set():
            self._heartbeat = time.monotonic()
            item = frames.get(0.05)
            if isinstance(item, Frame):
                session.tick(item.ts_ms)
                session.on_frame(item)
            elif item is NO_FRAME and not capture.in_flight():
                session.tick(now_ms())
            stamp = now_ms()
            session.release_due(stamp)
            while not capture.gaps.empty():
                gap = capture.gaps.get_nowait()
                session.add_capture_gap(gap.start_ms, gap.end_ms, gap.reason)
            if self._storage_level != applied_level:
                applied_level = self._storage_level
                session.set_storage_level(applied_level, stamp)

        self.phase = "finalizing"
        log.info("stopping capture")
        capture.stop()
        while True:
            item = frames.get(0.0)
            if not isinstance(item, Frame):
                break
            session.tick(item.ts_ms)
            session.on_frame(item)
        while not capture.gaps.empty():
            gap = capture.gaps.get_nowait()
            session.add_capture_gap(gap.start_ms, gap.end_ms, gap.reason)
        if self.touch is not None:
            self.touch.stop()
            if self.touch.state == "unavailable":
                log.warning("touch events were not available on this device")
        self.summary = session.finish(now_ms(), "stopped")
        if self.shell is not None:
            self.shell.stop_screenrecord()
            restore_touch_indicator(self.shell)
        _wake_lock(False)
        log.info(
            "session %s finished: %d frames, %d removed as transient",
            session.session_id, session.stats.frames_stored - session.stats.frames_removed,
            session.stats.frames_removed,
        )
        self._drain()
        return 0

    def _drain(self) -> None:
        """Deliver what is queued until done, aborted, or stuck without progress."""
        assert self.store is not None and self.delivery is not None
        self.phase = "draining"
        self.delivery.flush()
        names = [sink.name for sink in self.delivery.sinks]
        limit = float(self.config.storage.stop_drain_timeout_s)
        self.delivery.last_success_monotonic = time.monotonic()
        while not self._abort.is_set():
            pending = self.store.pending_total(names)
            if pending == 0:
                break
            if time.monotonic() - self.delivery.last_success_monotonic > limit:
                log.warning("%d deliveries still queued, leaving them for the next run", pending)
                break
            self._abort.wait(0.5)

    def _shutdown(self) -> None:
        if self.capture is not None and self.capture.state != "stopped":
            self.capture.stop()
        if self.delivery is not None:
            self.delivery.stop()
        self._watchdog_stop.set()
        if self._watchdog.is_alive():
            self._watchdog.join(timeout=5.0)
        if self.housekeeper is not None:
            try:
                self.housekeeper.recycle()
                self.housekeeper.prune_sessions()
            except Exception:  # noqa: BLE001
                log.exception("final cleanup failed")
        if self.phase != "failed":
            self.phase = "stopped"
        try:
            write_status(self.status())
        except OSError:
            pass
        if self.store is not None:
            self.store.close()


def import_video(config: Config, path: str, progress: Any = None) -> dict[str, Any]:
    """Reduce an existing recording to a bundle with the same rules as live capture."""
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    store = Store(directory / QUEUE_NAME)
    sinks = build_sinks(config.sinks)
    delivery = DeliveryManager(store, sinks)
    housekeeper = Housekeeper(config, store)
    frames = FrameQueue(capacity=4, drop_oldest=False)
    capture: FileCapture | None = None
    try:
        store.remove_unknown_sinks([sink.name for sink in sinks])
        recover_sessions(config, store, delivery)
        capture = FileCapture(path, frames)
        delivery.start()
        session = SessionWriter(config, store, delivery, new_session_id("rec-"), False, 0)
        session.begin(device=None, touch_log="unavailable")
        capture.start()
        last_report = 0.0
        last_house = 0.0
        applied_level = LEVEL_OK
        while True:
            item = frames.get(1.0)
            if item is None:
                break
            if not isinstance(item, Frame):
                continue
            session.tick(item.ts_ms)
            session.on_frame(item)
            session.release_due(item.ts_ms)
            clock = time.monotonic()
            if clock - last_house > 1.0:
                last_house = clock
                housekeeper.recycle()
                level = housekeeper.level()
                waited = 0.0
                while level == LEVEL_CRITICAL and waited < 300.0:
                    # Give deliveries a chance to free space before giving up.
                    time.sleep(1.0)
                    waited += 1.0
                    housekeeper.recycle()
                    level = housekeeper.level()
                if level == LEVEL_CRITICAL:
                    raise CaptureError("the phone is out of space and no destination is freeing any")
                if level != applied_level:
                    applied_level = level
                    session.set_storage_level(level, item.ts_ms)
            if progress is not None and clock - last_report > 1.0:
                last_report = clock
                progress(item.ts_ms, capture.info.duration_ms, session.stats)
        if capture.error:
            raise CaptureError(capture.error)
        summary = session.finish(capture.info.duration_ms, "end_of_recording")
        summary["session_dir"] = str(session.dir)
        delivery.flush()
        names = [sink.name for sink in sinks]
        delivery.last_success_monotonic = time.monotonic()
        while store.pending_total(names) > 0:
            if time.monotonic() - delivery.last_success_monotonic > config.storage.stop_drain_timeout_s:
                break
            time.sleep(0.5)
        summary["queued"] = store.pending_total(names)
        return summary
    finally:
        if capture is not None:
            capture.stop()
        delivery.stop()
        try:
            housekeeper.recycle()
            housekeeper.prune_sessions()
        finally:
            store.close()
