"""Command line interface used by the Termux menu.

    python -m screen_timeline start      begin recording in the background
    python -m screen_timeline stop       stop recording and write the bundle
    python -m screen_timeline status     show what the recorder is doing
    python -m screen_timeline configure  settings, destinations and ADB setup
    python -m screen_timeline import F   reduce an existing recording
    python -m screen_timeline flush      deliver what is still queued
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import logging.handlers
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .boot import (
    boot_installed,
    release_wake_lock,
    boot_script_path,
    install_boot,
    read_intent,
    termux_boot_app_installed,
    uninstall_boot,
    write_intent,
)
from .config import Config, ConfigError, config_path, load, redacted, state_dir
from .daemon import LOG_NAME, QUEUE_NAME, AlreadyRunning, DaemonLock, clear_status, read_status
from .recorder import Recorder, import_video
from .sinks import build_sinks
from .timeline import duration_label

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2
EXIT_BUSY = 3


def _say(text: str = "") -> None:
    print(text, flush=True)


def _load_config() -> Config:
    try:
        return load()
    except ConfigError as error:
        _say(f"The settings file {config_path()} has problems:")
        for problem in error.problems:
            _say(f"  - {problem}")
        _say("Fix them in the settings menu or edit the file.")
        raise SystemExit(EXIT_CONFIG) from None


def preflight(config: Config) -> list[str]:
    """Everything that would stop a recording from starting."""
    problems: list[str] = []
    for program in ("ffmpeg", "ffprobe"):
        if shutil.which(program) is None:
            problems.append(f"{program} is not installed. Run: pkg install ffmpeg")
    for module, package in (("numpy", "python-numpy"), ("cv2", "opencv-python")):
        if importlib.util.find_spec(module) is None:
            problems.append(f"Python module {module} is missing. Run: pkg install {package}")
    method = config.capture.method
    if method == "adb" and shutil.which("adb") is None:
        problems.append("adb is not installed. Run: pkg install android-tools")
    if method == "root" and shutil.which("su") is None:
        problems.append("su is not available, so the root capture method cannot work on this phone")
    if method == "command" and config.capture.command and shutil.which(config.capture.command[0]) is None:
        problems.append(f"capture command {config.capture.command[0]!r} was not found")
    return problems


def _setup_logging(foreground: bool) -> None:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(directory / LOG_NAME, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    ]
    if foreground:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _log_tail(lines: int = 6) -> list[str]:
    try:
        text = (state_dir() / LOG_NAME).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.strip().splitlines()[-lines:]


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


def _print_queue(status: dict[str, Any]) -> None:
    queue = status.get("queue") or {}
    if not queue:
        _say("  Destinations: none configured, files stay in the session folder")
        return
    for name, entry in queue.items():
        line = f"  {name} ({entry.get('type', '?')}): {entry.get('done', 0)} delivered, {entry.get('pending', 0)} queued"
        if entry.get("failed"):
            line += f", {entry['failed']} failed"
        if entry.get("blocked"):
            line += f" | paused: {entry['blocked']}"
        elif entry.get("last_error"):
            line += f" | last error: {entry['last_error']}"
        _say(line)


def _print_bundle_location(status: dict[str, Any]) -> None:
    """Say where the bundle can be found now."""
    session_dir = status.get("session_dir", "")
    if session_dir and os.path.isdir(session_dir):
        _say(f"Bundle on this phone: {session_dir}")
    elif status.get("delivered_to"):
        _say("Everything was delivered, so the recorder's own copy was removed. The bundle is at:")
    for location in status.get("delivered_to") or []:
        _say(f"  {location}")


def _print_status(status: dict[str, Any], alive: bool) -> None:
    phase = status.get("phase", "unknown")
    if not alive and phase not in ("stopped", "failed"):
        _say("Recorder: not running. The last run ended unexpectedly; its session is recovered on the next start.")
    else:
        labels = {
            "starting": "starting",
            "recording": "RECORDING",
            "finalizing": "writing the bundle",
            "draining": "stopped, still delivering queued files",
            "stopped": "not running",
            "failed": "failed",
        }
        _say(f"Recorder: {labels.get(phase, phase)}")
    if status.get("error"):
        _say(f"  Error: {status['error']}")
    if status.get("session_id"):
        _say(f"  Session: {status['session_id']}")
        _say(f"  Folder:  {status.get('session_dir', '')}")
    if phase == "recording" and status.get("started_ms"):
        _say(f"  Running for {duration_label(status['updated_ms'] - status['started_ms'])}")
    frames = status.get("frames")
    if frames:
        kept = frames["stored"] - frames["removed_as_transient"]
        _say(
            f"  Frames: {kept} kept ({_megabytes(frames['bytes'])}), {frames['removed_as_transient']} removed as transient, "
            f"{frames['returns']} returns, {frames['seen']} seen"
        )
        if frames.get("not_stored_low_space"):
            _say(f"  {frames['not_stored_low_space']} frames were not stored because free space was critically low")
    capture = status.get("capture")
    if capture and phase == "recording":
        line = f"  Capture: {capture['state']}"
        if capture.get("restarts"):
            line += f", {capture['restarts']} restarts"
        if capture.get("last_error") and capture["state"] != "running":
            line += f" | {capture['last_error']}"
        _say(line)
    touch = status.get("touch")
    if touch:
        _say(f"  Touch log: {touch['state']}, {touch['count']} touches")
    storage = status.get("storage")
    if storage:
        _say(
            f"  Storage: {storage['level']}, {_megabytes(storage['free_bytes'])} free, "
            f"{storage['recycled_files']} delivered files recycled"
        )
    _print_queue(status)
    if status.get("recovered_sessions"):
        _say(f"  Recovered unfinished sessions: {', '.join(status['recovered_sessions'])}")


def _wait_for_exit(pid: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if DaemonLock.holder_pid() is None:
            return True
        time.sleep(0.2)
    return DaemonLock.holder_pid() is None


def _signal_recorder(pid: int, sig: signal.Signals) -> None:
    """Signal the lock holder, refusing to hit a process id that was recycled.

    Between reading the holder and sending the signal the recorder can exit
    and the operating system can hand its pid to an unrelated process.
    The lock is read again immediately before the signal, and a vanished
    process is not an error: the goal was for it to go away.
    """
    if DaemonLock.holder_pid() != pid:
        return
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def cmd_start(args: argparse.Namespace) -> int:
    config = _load_config()
    problems = preflight(config)
    if problems:
        _say("Recording cannot start:")
        for problem in problems:
            _say(f"  - {problem}")
        return EXIT_FAILED
    for sink in build_sinks(config.sinks):
        for program in sink.missing_programs():
            _say(f"Note: destination '{sink.name}' needs {program}, which is not installed. Its files stay queued.")

    holder = DaemonLock.holder_pid()
    if holder is not None:
        status = read_status() or {}
        if status.get("phase") == "draining" and holder > 0:
            _say("The previous session is still delivering. Its queue is taken over by the new recording.")
            _signal_recorder(holder, signal.SIGTERM)
            if not _wait_for_exit(holder, 20):
                _say("The previous recorder did not exit. Use: stop --force")
                return EXIT_BUSY
        else:
            _say("A recording is already running.")
            _print_status(status, alive=True)
            return EXIT_BUSY

    if args.foreground:
        return cmd_run(argparse.Namespace(drain_only=False, foreground=True))

    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    clear_status()
    package_parent = str(Path(__file__).resolve().parent.parent)
    environment = dict(os.environ)
    environment["PYTHONPATH"] = package_parent + os.pathsep + environment.get("PYTHONPATH", "")
    with open(directory / LOG_NAME, "ab") as log_handle:
        child = subprocess.Popen(
            [sys.executable, "-m", "screen_timeline", "run"],
            stdin=subprocess.DEVNULL, stdout=log_handle, stderr=log_handle,
            start_new_session=True, env=environment, cwd=package_parent,
        )
    _say("Starting the recorder ...")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        status = read_status()
        if status and status.get("pid") == child.pid:
            if status.get("phase") == "recording":
                _say(f"Recording. Session {status.get('session_id')}")
                _say(f"Folder: {status.get('session_dir')}")
                _say("Stop it from the menu or with: python -m screen_timeline stop")
                return EXIT_OK
            if status.get("phase") == "failed":
                _say(f"Recording did not start: {status.get('error') or 'see the log'}")
                return EXIT_FAILED
        if child.poll() is not None:
            status = read_status() or {}
            _say(f"Recording did not start: {status.get('error') or 'the recorder exited'}")
            for line in _log_tail():
                _say(f"  {line}")
            return EXIT_FAILED
        time.sleep(0.2)
    if child.poll() is None:
        # The recorder searches for a working capture path for up to ten
        # minutes after a boot, because Wi-Fi and wireless debugging come
        # up late. A process that is still searching has not failed: it
        # must not be reported as dead, and the boot hook must not give up
        # its wake lock while it may still start recording.
        _say("The recorder is still starting; the search for a capture path can take several minutes after a boot.")
        _say("Check how it is doing with: python -m screen_timeline status")
        return EXIT_OK
    status = read_status() or {}
    _say(f"Recording did not start: {status.get('error') or 'the recorder exited'}")
    for line in _log_tail():
        _say(f"  {line}")
    return EXIT_FAILED


def cmd_run(args: argparse.Namespace) -> int:
    """Daemon entry point. Not meant to be called by hand."""
    config = _load_config()
    lock = DaemonLock()
    try:
        lock.acquire()
    except AlreadyRunning as error:
        print(str(error), file=sys.stderr)
        return EXIT_BUSY
    try:
        _setup_logging(getattr(args, "foreground", False))
        root_log = logging.getLogger("screen_timeline")
        root_log.info("screen-timeline %s starting (pid %d)", __version__, os.getpid())
        # The log is where a delivery problem is diagnosed months later, so
        # it records which destinations and capture method were in play,
        # with every credential masked.
        root_log.info(
            "configuration: %s",
            json.dumps(redacted(config), separators=(",", ":"), ensure_ascii=False, default=str),
        )
        return Recorder(config, drain_only=args.drain_only).run()
    finally:
        lock.release()


def cmd_stop(args: argparse.Namespace) -> int:
    # A stop is a decision, and it holds even when the recorder already died:
    # a crash leaves the resume intent standing, so clear it first, every time.
    write_intent(False)
    holder = DaemonLock.holder_pid()
    if holder is None:
        _say("No recording is running.")
        return EXIT_OK
    if holder <= 0:
        status = read_status() or {}
        if status.get("phase") == "recording" and status.get("session_id"):
            # The lock holder's process id is unreadable, but a recording is
            # live: the intent cleared above must stand again, or a power
            # loss would skip the auto-resume of a recording that never
            # actually stopped.
            write_intent(True, status["session_id"])
        _say("A recorder holds the lock but its process id is unknown. Stop it manually.")
        return EXIT_FAILED
    was_draining = (read_status() or {}).get("phase") == "draining"
    _signal_recorder(holder, signal.SIGTERM)
    _say("Stopping delivery ..." if was_draining else "Stopping the recording ...")
    started = time.monotonic()
    announced = False
    while DaemonLock.holder_pid() is not None:
        phase = (read_status() or {}).get("phase", "")
        if phase == "finalizing" and not announced:
            _say("Writing the bundle ...")
            announced = True
        if phase == "draining" and not args.wait and not was_draining:
            break
        elapsed = time.monotonic() - started
        if args.force and elapsed > 10:
            _signal_recorder(holder, signal.SIGKILL)
            _wait_for_exit(holder, 5)
            _say("Forced the recorder to exit. Its session is recovered on the next start.")
            return EXIT_OK
        if not args.wait and elapsed > 90:
            _say("The recorder is still busy. Check again with: status. Use stop --force to end it now.")
            return EXIT_FAILED
        time.sleep(0.25)
    status = read_status() or {}
    summary = status.get("summary")
    if summary:
        counts = summary["counts"]
        _say(
            f"Session {status.get('session_id')} recorded {duration_label(summary['duration_ms'])}: "
            f"{counts['frames']} frames kept, {counts['frames_removed_as_transient']} removed as transient."
        )
        _print_bundle_location(status)
    queue = status.get("queue") or {}
    pending = sum(int(entry.get("pending", 0)) for entry in queue.values())
    if DaemonLock.holder_pid() is not None:
        if pending:
            _say(f"{pending} files are still being delivered in the background.")
        else:
            _say("The recorder is finishing up.")
    elif pending:
        _say(f"{pending} files could not be delivered yet. They are sent on the next start, or with: flush")
    _print_queue(status)
    return EXIT_OK


def cmd_resume(args: argparse.Namespace) -> int:
    """Recover what a previous run owed and record again if it was recording.

    Run by the boot hook after a reboot. A phone that lost power in the
    middle of a recording comes back recording; one that was stopped on
    purpose only delivers what is still queued.
    """
    holder = DaemonLock.holder_pid()
    if holder is not None:
        # A recording is already running; its own wake lock governs, and the
        # phone should stay awake while it works.
        _say("A recording is already running.")
        return EXIT_OK
    hand_back = True
    try:
        intent = read_intent()
        if intent.get("recording"):
            previous = intent.get("session_id") or "an earlier session"
            _say(f"The phone went down during {previous}. Recovering it and recording again ...")
            config = _load_config()
            if not config.storage.resume_on_boot:
                _say("storage.resume_on_boot is off, so only the queued files are delivered.")
                cmd_flush(argparse.Namespace())
                return EXIT_OK
            started = cmd_start(argparse.Namespace(foreground=False))
            if started == EXIT_OK:
                # The recorder is up (or still searching for a capture path,
                # which is not a failure): the phone must stay awake, and
                # the boot hook's lock is what keeps it so.
                hand_back = False
            return started
        _say("The last run was stopped on purpose. Delivering what is still queued ...")
        cmd_flush(argparse.Namespace())
        return EXIT_OK
    finally:
        # The boot hook takes the wake lock before this command runs. Every
        # way out except a recording that came back up has to hand it back,
        # including a settings file that fails to load: a lock held through
        # a broken config would drain the battery on every boot until
        # someone fixed it by hand.
        if hand_back:
            release_wake_lock()


def cmd_install_boot(args: argparse.Namespace) -> int:
    """Install (or refresh) the boot hook that resumes recording after a reboot."""
    script = install_boot()
    _say(f"Boot hook installed: {script}")
    if not termux_boot_app_installed():
        _say(
            "The Termux:Boot app is not installed. Install it (F-Droid or Play Store, same source as "
            "Termux), open it once, and the hook runs at every boot."
        )
    else:
        _say("Termux:Boot is installed; the hook runs at every boot.")
    _say("Remove the file, or turn off storage.resume_on_boot, to stop resuming.")
    return EXIT_OK


def cmd_boot_status(args: argparse.Namespace) -> int:
    """One line the menu can grep: whether the boot hook is present."""
    if boot_installed():
        _say(f"Boot hook: installed at {boot_script_path()}")
    else:
        _say("Boot hook: not present")
    _say("Termux:Boot app: " + ("found" if termux_boot_app_installed() else "missing"))
    intent = read_intent()
    _say(
        "Last run: " + ("was recording" if intent.get("recording") else "was stopped")
        + (f" (session {intent.get('session_id')})" if intent.get("session_id") else "")
    )
    return EXIT_OK


def cmd_uninstall_boot(args: argparse.Namespace) -> int:
    if uninstall_boot():
        _say("Boot hook removed. Recording no longer resumes after a reboot.")
    else:
        _say("No boot hook was installed.")
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    status = read_status()
    holder = DaemonLock.holder_pid()
    if args.json:
        import json

        print(json.dumps({"running": holder is not None, "status": status}, indent=1))
        return EXIT_OK
    if status is None:
        _say("Recorder: not running. Nothing has been recorded yet.")
        return EXIT_OK
    _print_status(status, alive=holder is not None)
    return EXIT_OK


def cmd_flush(args: argparse.Namespace) -> int:
    if DaemonLock.holder_pid() is not None:
        _say("The recorder is running and already delivers the queue.")
        return EXIT_BUSY
    _say("Delivering queued files ...")
    code = cmd_run(argparse.Namespace(drain_only=True, foreground=False))
    status = read_status() or {}
    _print_queue(status)
    return code


def cmd_retry_failed(args: argparse.Namespace) -> int:
    from .store import Store

    if DaemonLock.holder_pid() is not None:
        _say("Stop the recorder first.")
        return EXIT_BUSY
    store = Store(state_dir() / QUEUE_NAME)
    try:
        count = store.retry_failed()
    finally:
        store.close()
    _say(f"{count} failed deliveries were put back in the queue. Run flush or start a recording to send them.")
    return EXIT_OK


def cmd_import(args: argparse.Namespace) -> int:
    config = _load_config()
    problems = [p for p in preflight(config) if "adb" not in p and "su is" not in p and "capture command" not in p]
    if problems:
        for problem in problems:
            _say(f"  - {problem}")
        return EXIT_FAILED
    path = os.path.abspath(os.path.expanduser(args.video))
    if not os.path.isfile(path):
        _say(f"Not a file: {path}")
        return EXIT_FAILED
    lock = DaemonLock()
    try:
        lock.acquire()
    except AlreadyRunning:
        _say("Stop the live recording first: both use the same delivery queue.")
        return EXIT_BUSY
    _setup_logging(False)

    def progress(position_ms: int, duration_ms: int, stats: Any) -> None:
        share = 100.0 * position_ms / duration_ms if duration_ms else 0.0
        sys.stdout.write(
            f"\r  {share:5.1f} %  {duration_label(position_ms)} of {duration_label(duration_ms)}, "
            f"{stats.frames_stored - stats.frames_removed} frames kept   "
        )
        sys.stdout.flush()

    try:
        _say("Reading the recording ...")
        summary = import_video(config, path, progress)
    except Exception as error:  # noqa: BLE001 - report any failure to the menu user
        _say("")
        _say(f"Import failed: {error}")
        logging.getLogger("screen_timeline").exception("import failed")
        return EXIT_FAILED
    finally:
        lock.release()
    counts = summary["counts"]
    _say("")
    _say(
        f"Done: {duration_label(summary['duration_ms'])} reduced to {counts['frames']} frames "
        f"({_megabytes(summary['frame_bytes'])}), {counts['frames_removed_as_transient']} removed as transient."
    )
    _say(f"Bundle: {summary['session_dir']}")
    if summary.get("queued"):
        _say(f"{summary['queued']} files are still queued for delivery. Send them with: flush")
    return EXIT_OK


def cmd_configure(args: argparse.Namespace) -> int:
    from .wizard import run_wizard

    return run_wizard()


def cmd_setup_adb(args: argparse.Namespace) -> int:
    from .config import save
    from .wizard import setup_adb

    config = _load_config()
    if setup_adb(config):
        save(config)
        _say(f"Saved to {config_path()}")
        return EXIT_OK
    return EXIT_FAILED


def cmd_test_destinations(args: argparse.Namespace) -> int:
    from .wizard import test_destinations

    return EXIT_OK if test_destinations(_load_config()) else EXIT_FAILED


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m screen_timeline", description=__doc__.split("\n")[0])
    parser.add_argument("--version", action="version", version=f"screen-timeline {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    start = commands.add_parser("start", help="begin recording in the background")
    start.add_argument("--foreground", action="store_true", help="stay attached and log to the terminal")
    start.set_defaults(handler=cmd_start)

    stop = commands.add_parser("stop", help="stop recording and write the bundle")
    stop.add_argument("--wait", action="store_true", help="wait until every queued file is delivered")
    stop.add_argument("--force", action="store_true", help="kill the recorder if it does not stop")
    stop.set_defaults(handler=cmd_stop)

    status = commands.add_parser("status", help="show what the recorder is doing")
    status.add_argument("--json", action="store_true", help="print the raw status")
    status.set_defaults(handler=cmd_status)

    run = commands.add_parser("run", help=argparse.SUPPRESS)
    run.add_argument("--drain-only", action="store_true")
    run.set_defaults(handler=cmd_run, foreground=False)

    commands.add_parser("flush", help="deliver what is still queued").set_defaults(handler=cmd_flush)
    commands.add_parser("retry-failed", help="queue permanently failed deliveries again").set_defaults(
        handler=cmd_retry_failed
    )

    importer = commands.add_parser("import", help="reduce an existing recording to a bundle")
    importer.add_argument("video", help="path of the recording")
    importer.set_defaults(handler=cmd_import)

    commands.add_parser("resume", help="recover after a reboot and keep recording").set_defaults(handler=cmd_resume)
    commands.add_parser("install-boot", help="install the boot hook that resumes recording").set_defaults(
        handler=cmd_install_boot
    )
    commands.add_parser("uninstall-boot", help="remove the boot hook").set_defaults(handler=cmd_uninstall_boot)
    commands.add_parser("boot-status", help="show the boot hook and resume state").set_defaults(
        handler=cmd_boot_status
    )
    commands.add_parser("configure", help="settings, destinations and ADB setup").set_defaults(handler=cmd_configure)
    commands.add_parser("setup-adb", help="pair and connect ADB to this phone").set_defaults(handler=cmd_setup_adb)
    commands.add_parser("test-destinations", help="check every enabled destination").set_defaults(
        handler=cmd_test_destinations
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        _say("")
        return 130
