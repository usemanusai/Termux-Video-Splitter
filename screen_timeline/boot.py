"""Surviving power loss and reboots.

A recording has to behave as if nothing happened after the phone dies: the
session that was interrupted is recovered and delivered, and if the phone
was recording when it went down, recording starts again on its own.

Two pieces make that work. An intent file records whether the last run was
recording; it is written when recording starts and cleared only by a clean
stop, so a crash, a killed process or a dead battery all leave it standing.
A boot hook (installed for the Termux:Boot app) runs ``resume`` when the
phone starts, which recovers what the old session still owed, delivers it,
and starts a new recording linked to the one it lost.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

from .config import state_dir
from .durable import atomic_write_text

log = logging.getLogger("screen_timeline.boot")

INTENT_NAME = "recording-intent.json"
BOOT_DIR_NAME = ".termux/boot"
BOOT_SCRIPT_NAME = "screen-timeline-resume"
BOOT_MARKER = "installed by screen-timeline"
# Android needs a moment after boot before ADB, Wi-Fi and storage are usable.
BOOT_DELAY_S = 20
TERMUX_SHEBANG = "#!/data/data/com.termux/files/usr/bin/sh"


def intent_path() -> Path:
    from .config import state_dir

    return state_dir() / INTENT_NAME


def write_intent(recording: bool, session_id: str = "") -> None:
    """Record whether the last run was recording, durably.

    Cleared only by a clean stop. A crash, a watchdog kill or a dead battery
    leave it standing, which is what makes a reboot resume instead of waiting.
    """
    payload = {"recording": bool(recording), "session_id": session_id}
    try:
        atomic_write_text(intent_path(), json.dumps(payload), mode=0o600)
    except OSError as error:
        log.warning("could not write the recording intent: %s", error)


def read_intent() -> dict[str, object]:
    """The last run's intent, or "not recording" when it is missing or torn."""
    try:
        data = json.loads(intent_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"recording": False, "session_id": ""}
    if not isinstance(data, dict):
        return {"recording": False, "session_id": ""}
    return {
        "recording": bool(data.get("recording")),
        "session_id": str(data.get("session_id") or ""),
    }


def boot_dir() -> Path:
    override = os.environ.get("SCREEN_TIMELINE_BOOT_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / BOOT_DIR_NAME


def boot_script_path() -> Path:
    return boot_dir() / BOOT_SCRIPT_NAME


def package_parent() -> Path:
    """The folder that holds the ``screen_timeline`` package.

    The package ships as a loose folder, not installed into site-packages, so
    a fresh boot process cannot import it without the path it lives in. The
    hook bakes this path in at install time, when it is known.
    """
    return Path(__file__).resolve().parent.parent


def boot_script_text() -> str:
    log_path = state_dir() / "boot.log"
    return "\n".join(
        [
            TERMUX_SHEBANG,
            f"# {BOOT_MARKER}. Resumes recording after a reboot when the",
            "# previous run was still recording. Remove this file to stop that.",
            f'PYTHONPATH="{package_parent()}${{PYTHONPATH:+:$PYTHONPATH}}"',
            "export PYTHONPATH",
            "termux-wake-lock 2>/dev/null",
            f"sleep {BOOT_DELAY_S}",
            f'LOG="{log_path}"',
            'mkdir -p "$(dirname "$LOG")"',
            # Every boot appends a few lines; keep the last megabyte so a
            # phone that reboots every day cannot grow the file for ever.
            'if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 1048576 ]; then',
            '  tail -c 524288 "$LOG" > "$LOG.cut" && mv "$LOG.cut" "$LOG"',
            "fi",
            '"$PREFIX/bin/python" -m screen_timeline resume >> "$LOG" 2>&1',
            # The hook takes the wake lock for the recording that may start;
            # resume hands it back when nothing ends up recording.
            "",
        ]
    )


def install_boot() -> Path:
    """Write the Termux:Boot hook and make it executable."""
    script = boot_script_path()
    script.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(script, boot_script_text(), mode=0o700)
    log.info("boot hook installed at %s", script)
    return script


def uninstall_boot() -> bool:
    script = boot_script_path()
    if script.exists():
        try:
            if BOOT_MARKER not in script.read_text(encoding="utf-8"):
                # The name is reserved, but the file is not ours: a script
                # the user wrote there must not be destroyed on their behalf.
                log.warning("%s exists but was not installed by screen-timeline; leaving it alone", script)
                return False
        except OSError:
            return False
    try:
        script.unlink()
    except OSError:
        return False
    return True


def boot_installed() -> bool:
    script = boot_script_path()
    if not script.exists():
        return False
    try:
        return BOOT_MARKER in script.read_text(encoding="utf-8")
    except OSError:
        return False


def release_wake_lock() -> None:
    """Give back the wake lock the boot hook took, when no recording lives on.

    The hook takes the lock before it knows whether a recording will start.
    Resume calls this on every path that ends without a live recording, so a
    delivery-only boot does not keep the phone awake for ever.
    """
    program = shutil.which("termux-wake-unlock")
    if program is None:
        return
    try:
        subprocess.run(
            [program], capture_output=True, timeout=10, stdin=subprocess.DEVNULL, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        log.warning("could not release the wake lock: %s", error)


def termux_boot_app_installed() -> bool:
    """Whether the Termux:Boot app is present to run the hook at boot."""
    app = Path("/data/data/com.termux.boot") 
    return app.exists() or shutil.which("termux-boot") is not None
