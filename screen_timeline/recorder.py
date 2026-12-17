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
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from . import __version__
from .android import (
    UNLIMITED_RECORDING_SDK,
    DeviceError,
    DeviceShell,
    capture_command_variants,
    find_device,
)
from .battery import read_battery, should_stop
from .boot import write_intent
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


def configured_sink_names(config: Config) -> list[str]:
    """Every destination the configuration names, enabled or not.

    The queue may only forget rows for destinations the user removed
    altogether. A destination that is merely disabled keeps its backlog:
    deleting it would silence files that were never delivered, and leave
    their local copies unrecyclable for ever.
    """
    names: list[str] = []
    for entry in config.sinks:
        name = entry.get("name") if isinstance(entry, dict) else None
        if isinstance(name, str) and name:
            names.append(name)
    return names

# How long the processing loop may go without a beat before the watchdog
# treats it as hung. The loop wakes many times a second, so this only trips
# on a genuine stall.
STALL_LIMIT_S = 60.0

# How often the battery is checked. A discharge from 100 % takes hours, so a
# slow cadence costs nothing and still stops well before the phone does.
BATTERY_CHECK_S = 120.0

# A boot needs time before Wi-Fi, wireless debugging and storage answer: the
# capture search is retried on this cadence instead of giving up at once.
# Twenty tries spread over about ten minutes cover a slow phone startup.
STARTUP_RETRY_S = 30.0
STARTUP_ATTEMPTS = 20

# How long a candidate capture command is watched before it counts as
# working: one that is still recording when the window closes is accepted,
# one that has already exited is rejected with its own error.
PROBE_SECONDS = 4


@dataclass
class CapturePlan:
    """One way of getting frames off the device, ready to be tried."""

    method: str
    shell: DeviceShell | None
    argv: Callable[[], list[str]]
    rotate_after: float | None
    device: dict[str, Any]
    probe: bool = True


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
        self.plan: CapturePlan | None = None
        self.summary: dict[str, Any] | None = None
        self.recovered: list[str] = []
        self.resumed_from: str = ""
        self._stop_reason = ""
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
            # An error can carry the whole list of attempt lines; the status
            # file is read by the menu, so keep it to one line.
            "error": " ".join(self.error.split()),
            "started_ms": self._started_ms,
            "updated_ms": now_ms(),
            "method": self.plan.method if self.plan is not None else self.config.capture.method,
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

    def _prepare_device(self) -> dict[str, Any]:
        """Find a way to capture this screen, trying every path there is.

        A search that fails right after a boot is retried: Wi-Fi and wireless
        debugging often come up long after the boot hook has run. The retry
        gives up only when the stop was requested or the budget is spent.
        """
        for attempt in range(1, STARTUP_ATTEMPTS + 1):
            try:
                plan = self._search_capture()
            except DeviceError as error:
                if self._stop.is_set():
                    raise
                log.warning(
                    "capture search %d/%d failed: %s", attempt, STARTUP_ATTEMPTS, " ".join(str(error).split())
                )
                if attempt == STARTUP_ATTEMPTS:
                    raise
                self._stop.wait(STARTUP_RETRY_S)
                continue
            self.plan = plan
            break
        self.shell = plan.shell
        if plan.shell is not None:
            restore_touch_indicator(plan.shell)
            capture = self.config.capture
            if capture.show_touches:
                try:
                    previous = plan.shell.get_show_touches()
                    marker = state_dir() / TOUCH_MARKER
                    marker.write_text(f"{plan.shell.method}\n{plan.shell.serial}\n{previous}\n", encoding="utf-8")
                    plan.shell.set_show_touches("1")
                except (DeviceError, OSError) as error:
                    log.warning("could not turn on the touch indicator: %s", error)
        return plan.device

    def _search_capture(self) -> CapturePlan:
        """Build capture plans in preference order and keep the first that runs."""
        self._search_notes = []
        attempts: list[str] = self._search_notes
        for plan in self._capture_plans():
            reason = self._probe_plan(plan) if plan.probe else ""
            if reason:
                attempts.append(reason)
                log.warning("capture path rejected: %s", reason)
                continue
            if plan.shell is not None and plan.device:
                log.info(
                    "capturing with %s on %s (%s, SDK %s)",
                    plan.method, plan.shell.serial or "local", plan.device.get("model"), plan.device.get("sdk"),
                )
            return plan
        if not attempts:
            raise DeviceError(
                "no capture path is configured: install adb (pkg install android-tools) or enable root capture"
            )
        raise DeviceError("no capture path worked:\n  " + "\n  ".join(attempts))

    def _capture_plans(self) -> Iterator[CapturePlan]:
        capture = self.config.capture
        order = [capture.method] + [method for method in ("adb", "root", "command") if method != capture.method]
        for method in order:
            if method == "command":
                if capture.command:
                    # An explicit command is the user's own choice: there is
                    # nothing to verify against this device. The list is
                    # bound by value so a later loop pass cannot change what
                    # an already yielded plan would run.
                    command = list(capture.command)
                    yield CapturePlan(
                        "command", None, lambda command=command: list(command), None, {}, probe=False
                    )
                continue
            shell = self._shell_for(method)
            if shell is None:
                continue
            try:
                facts = shell.facts()
            except DeviceError as error:
                log.warning("%s is not usable: %s", method, error)
                continue
            unlimited = facts.sdk >= UNLIMITED_RECORDING_SDK
            limit_s = 0 if unlimited else capture.segment_seconds
            rotate_after = None if unlimited else capture.segment_seconds - capture.overlap_ms / 1000.0
            device = {"model": facts.model, "release": facts.release, "sdk": facts.sdk, "screen": facts.screen}
            for command in capture_command_variants(capture, limit_s):
                yield CapturePlan(
                    method,
                    shell,
                    lambda shell=shell, command=command: shell.argv(command, binary=True),
                    rotate_after,
                    device,
                )

    def _shell_for(self, method: str) -> DeviceShell | None:
        if method == "root":
            shell = DeviceShell("root", "")
            return shell if shell.usable() else None
        try:
            serial, attempts = find_device(self.config.capture.adb_serial)
        except DeviceError as error:
            log.warning("adb search failed: %s", error)
            self._search_notes.extend(line.strip() for line in str(error).splitlines()[-6:])
            return None
        for attempt in attempts:
            log.debug("adb tried %s: %s", attempt.target, attempt.outcome)
        if len(attempts) > 1:
            log.info("reached %s after trying %s", serial, ", ".join(a.target for a in attempts[:-1]))
        shell = DeviceShell("adb", serial)
        return shell if shell.usable() else None

    def _probe_plan(self, plan: CapturePlan) -> str:
        """Run the planned capture briefly; empty result means it works.

        The production command itself is probed, not a shortened preview: a
        screenrecord build can accept a three-second time limit while
        rejecting the production one, and a probe that validated a different
        command would bless a path that then fails on every real segment.
        The command is given a few seconds to prove it stays alive; one
        that exits inside the window is rejected with its own error.
        """
        try:
            argv = plan.argv()
        except DeviceError as error:
            return f"{plan.method}: {error}"
        try:
            process = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        except OSError as error:
            return f"{plan.method}: cannot start the capture command ({error})"
        try:
            process.wait(timeout=PROBE_SECONDS)
        except subprocess.TimeoutExpired:
            # Still running when the window closed: the command is accepted
            # and would have kept recording.
            process.kill()
            process.communicate()
            return ""
        stderr = process.stderr.read() if process.stderr is not None else b""
        process.stdout.close()
        process.stderr.close()
        detail = stderr.decode("utf-8", "replace").strip().splitlines()
        verb = detail[-1] if detail else f"exit status {process.returncode}"
        return f"{plan.method}: {' '.join(argv)} exited immediately ({verb})"

    def _capture_argv(self) -> list[str]:
        plan = self.plan
        if plan is None:
            raise CaptureError("no capture path has been established yet")
        return plan.argv()

    def _reconnect(self, reason: str) -> None:
        """Called by the capture supervisor after a failed segment.

        The whole search runs again, so a new wireless debugging port, a
        restarting adb daemon or a capture flag this device dislikes all
        resolve themselves without the user touching anything.
        """
        if self._stop.is_set():
            return
        log.warning("capture failed (%s), searching for a working path again", reason)
        try:
            plan = self._search_capture()
        except DeviceError as error:
            log.warning("no capture path is available right now: %s", error)
            return
        if self._stop.is_set():
            # The search with its probes can outlast a stop request; the
            # result must not spawn new work after the shutdown began.
            return
        previous, self.plan = self.plan, plan
        if plan.shell is not None:
            self.shell = plan.shell
        if self.capture is not None:
            # The new path decides the rotation: a session that started on a
            # user command has none, but a device whose screenrecord has a
            # hard time limit needs the overlap rotation to be seamless.
            self.capture.update_rotation(plan.rotate_after)
        self._restart_touch_reader(previous, plan)
        log.info("capture resumed on %s", plan.method)

    def _restart_touch_reader(self, previous: CapturePlan | None, plan: CapturePlan) -> None:
        """Keep getevent on the same device the frames now come from."""
        if not self.config.capture.log_touch_events or plan.shell is None:
            return
        touch = self.touch
        if touch is None:
            # A session that started on a configured command has no touch
            # reader yet; the device it just found is worth logging.
            self.touch = TouchLogger(plan.shell, self._on_touch)
            self.touch.start()
            return
        old = previous.shell if previous is not None else None
        if old is not None and (old.method, old.serial) == (plan.shell.method, plan.shell.serial):
            return
        if old is None:
            # The reader already holds this shell object.
            touch.replace_shell(plan.shell)
            return
        touch.stop()
        self.touch = TouchLogger(plan.shell, self._on_touch)
        self.touch.start()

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
            discarded = self.store.remove_unknown_sinks(configured_sink_names(self.config))
            if discarded:
                log.warning("discarded %d queued deliveries for destinations that no longer exist", discarded)
            self.housekeeper = Housekeeper(self.config, self.store)
            recovered = recover_sessions(self.config, self.store, self.delivery)
            self.recovered = [session_id for session_id, _source in recovered]
            # Continue the story: a live session that a reboot interrupted is
            # the one this new recording follows on from.
            self.resumed_from = next(
                (session_id for session_id, source in reversed(recovered) if source == "live"), ""
            )
            self.delivery.start()
            self._watchdog.start()
            if self.drain_only:
                restore_touch_indicator()
                self._drain()
                return 0
            return self._record()
        except (DeviceError, CaptureError, OSError, RuntimeError, sqlite3.Error) as error:
            self.phase = "failed"
            self.error = str(error)
            log.error("recorder failed: %s", error)
            return 1
        finally:
            self._shutdown()

    def _record(self) -> int:
        device = self._prepare_device()
        assert self.plan is not None
        _wake_lock(True)
        frames = FrameQueue(capacity=6, drop_oldest=True)
        capture_config = self.config.capture
        self.capture = LiveCapture(
            self._capture_argv, frames, capture_config.flush_gap_ms, self.plan.rotate_after,
            on_failure=self._reconnect,
        )
        origin = now_ms()
        assert self.store is not None and self.delivery is not None
        self.session = SessionWriter(self.config, self.store, self.delivery, new_session_id(), True, origin)
        wants_touch = self.shell is not None and capture_config.log_touch_events
        if wants_touch:
            self.touch = TouchLogger(self.shell, self._on_touch)
            self.touch.start()
        facts: dict[str, Any] = {"touch_log": "available" if wants_touch else "unavailable"}
        if self.resumed_from:
            facts["resumed_from"] = self.resumed_from
        self.session.begin(device=device or None, **facts)
        # Written after the session exists: from here on, a dead battery or a
        # reboot must lead to recording again, not to a silent stop.
        write_intent(True, self.session.session_id)
        self.capture.start()
        self.phase = "recording"
        log.info("recording session %s", self.session.session_id)

        session, capture = self.session, self.capture
        applied_level = LEVEL_OK
        next_battery_check = time.monotonic() + BATTERY_CHECK_S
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
            if time.monotonic() >= next_battery_check:
                next_battery_check = time.monotonic() + BATTERY_CHECK_S
                state = read_battery()
                if should_stop(state, capture_config.battery_stop_percent):
                    log.warning(
                        "battery at %d%% and discharging: stopping cleanly so the bundle is written",
                        state.percent if state else -1,
                    )
                    session.journal.write("battery_stop", now_ms(), percent=state.percent if state else None)
                    self._stop_reason = "battery low"
                    self._stop.set()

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
        self.summary = session.finish(now_ms(), self._stop_reason or "stopped")
        write_intent(False)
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
        store.remove_unknown_sinks(configured_sink_names(config))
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
        if capture.truncated:
            # The decoder gave out before the file ended. Everything up to
            # the last decoded frame is kept, and the bundle says so instead
            # of passing the source's full duration off as covered.
            summary = session.finish(session.last_ts_ms, "decoder_stopped_early")
        else:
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
