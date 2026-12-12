"""Surviving power loss and reboots: the intent, the boot hook, the battery."""

from __future__ import annotations

import argparse
import time

import screen_timeline.boot as boot
from screen_timeline.boot import (
    BOOT_DELAY_S,
    BOOT_MARKER,
    boot_installed,
    boot_script_path,
    install_boot,
    read_intent,
    uninstall_boot,
    write_intent,
)
from screen_timeline.battery import BatteryState, parse_battery, should_stop


def test_the_intent_survives_a_crash(home):
    write_intent(True, "20260101-000000-abcd")
    assert read_intent() == {"recording": True, "session_id": "20260101-000000-abcd"}
    write_intent(False)
    assert read_intent() == {"recording": False, "session_id": ""}


def test_a_torn_intent_reads_as_not_recording(home):
    write_intent(True, "s1")
    path = boot.intent_path()
    # A battery can die half way through any file that is not atomic; the
    # intent is, so simulate an ancient torn file instead.
    torn = path.with_name(".torn")
    torn.write_text('{"recording": true, "sess', encoding="utf-8")
    torn.replace(path)
    assert read_intent() == {"recording": False, "session_id": ""}
    assert not path.exists() or path.read_text(encoding="utf-8").startswith("{")


def test_a_missing_intent_means_not_recording(home):
    assert read_intent() == {"recording": False, "session_id": ""}


def test_the_boot_hook_is_executable_and_runs_resume(home, monkeypatch):
    monkeypatch.setenv("SCREEN_TIMELINE_BOOT_DIR", str(home / ".termux" / "boot"))
    script = install_boot()
    assert script == boot_script_path()
    assert script.exists()
    assert script.stat().st_mode & 0o111, "Termux:Boot only runs executable scripts"
    text = script.read_text(encoding="utf-8")
    assert text.startswith("#!/data/data/com.termux/files/usr/bin/sh")
    assert "termux-wake-lock" in text, "the wiki: take the wake lock as the first thing"
    assert f"sleep {BOOT_DELAY_S}" in text, "the device needs a moment before ADB and Wi-Fi answer"
    assert "screen_timeline resume" in text
    assert BOOT_MARKER in text
    assert boot_installed()
    assert uninstall_boot()
    assert not boot_installed()
    assert not uninstall_boot()


def test_a_foreign_boot_script_is_left_alone(home, monkeypatch):
    monkeypatch.setenv("SCREEN_TIMELINE_BOOT_DIR", str(home / ".termux" / "boot"))
    script = boot_script_path()
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("#!/data/data/com.termux/files/usr/bin/sh\nsshd\n", encoding="utf-8")
    assert not boot_installed(), "a script the user wrote must not be reported as ours"


def test_the_boot_hook_bakes_in_where_the_package_lives(home, monkeypatch):
    """A fresh boot process cannot import the package without its folder."""
    monkeypatch.setenv("SCREEN_TIMELINE_BOOT_DIR", str(home / ".termux" / "boot"))
    script = install_boot()
    text = script.read_text(encoding="utf-8")
    assert f'PYTHONPATH="{boot.package_parent()}' in text
    assert "export PYTHONPATH" in text


def test_stop_without_a_running_recorder_still_cancels_the_resume(home, monkeypatch):
    """A stop after a crash must stand, or the next boot records again."""
    from screen_timeline import cli

    write_intent(True, "s1")
    assert cli.cmd_stop(argparse.Namespace(wait=False, force=False)) == 0
    assert read_intent() == {"recording": False, "session_id": ""}


def test_resume_releases_the_wake_lock_when_nothing_records(home, monkeypatch):
    from screen_timeline import cli

    released: list[bool] = []
    monkeypatch.setattr(cli, "release_wake_lock", lambda: released.append(True))
    monkeypatch.setattr(cli, "cmd_flush", lambda args: 0)

    write_intent(False)
    cli.cmd_resume(argparse.Namespace())
    assert released == [True], "a delivery-only boot must not keep the phone awake"


def test_resume_releases_the_wake_lock_when_the_recorder_fails_to_start(home, monkeypatch):
    from screen_timeline import cli
    from screen_timeline.config import Config, save

    save(Config())
    released: list[bool] = []
    monkeypatch.setattr(cli, "release_wake_lock", lambda: released.append(True))
    monkeypatch.setattr(cli, "cmd_start", lambda args: 1)
    write_intent(True, "s1")

    assert cli.cmd_resume(argparse.Namespace()) == 1
    assert released == [True]


def test_resume_keeps_the_wake_lock_while_a_recording_runs(home, monkeypatch):
    from screen_timeline import cli
    from screen_timeline.config import Config, save

    save(Config())
    released: list[bool] = []
    monkeypatch.setattr(cli, "release_wake_lock", lambda: released.append(True))
    monkeypatch.setattr(cli, "cmd_start", lambda args: 0)
    write_intent(True, "s1")

    assert cli.cmd_resume(argparse.Namespace()) == 0
    assert released == [], "the recording holds its own lock; the boot lock stays for it"


def test_battery_parsing_tolerates_script_chatter():
    assert parse_battery('{"percentage": 42, "status": "DISCHARGING"}') == BatteryState(42, False)
    assert parse_battery('{"percentage": 100, "status": "Full"}') == BatteryState(100, True)
    assert parse_battery("warning: something\n{\"percentage\": 9, \"status\": \"Charging\"}") == BatteryState(9, True)
    assert parse_battery("") is None
    assert parse_battery("not json") is None
    assert parse_battery('{"percentage": "high", "status": "DISCHARGING"}') is None


def test_the_battery_stop_rule():
    assert should_stop(BatteryState(4, False), 5)
    assert not should_stop(BatteryState(6, False), 5)
    assert not should_stop(BatteryState(1, True), 5), "a charging phone must not be stopped"
    assert not should_stop(BatteryState(1, False), 0), "0 disables the check"
    assert not should_stop(None, 5), "no battery reading means no decision"


def test_resume_starts_a_new_recording_only_after_a_crash(home, monkeypatch):
    from screen_timeline import cli

    started: list[argparse.Namespace] = []
    monkeypatch.setattr(cli, "cmd_start", lambda args: started.append(args) or 0)
    flushed: list[argparse.Namespace] = []
    monkeypatch.setattr(cli, "cmd_flush", lambda args: flushed.append(args) or 0)

    # Stopped on purpose: nothing restarts, the queue is still delivered.
    write_intent(False)
    assert cli.cmd_resume(argparse.Namespace()) == 0
    assert started == [] and flushed

    # Was recording: the boot hook must start the recorder again.
    write_intent(True, "s1")
    assert cli.cmd_resume(argparse.Namespace()) == 0
    assert len(started) == 1 and flushed == [argparse.Namespace()] or flushed == []

    # Already running: never start a second recorder.
    started.clear()
    from screen_timeline.daemon import DaemonLock

    lock = DaemonLock()
    lock.acquire()
    try:
        assert cli.cmd_resume(argparse.Namespace()) == 0
        assert started == []
    finally:
        lock.release()


def test_resume_honours_resume_on_boot(home, monkeypatch):
    from screen_timeline import cli
    from screen_timeline.config import Config, save

    config = Config()
    config.storage.resume_on_boot = False
    save(config)
    started: list[argparse.Namespace] = []
    monkeypatch.setattr(cli, "cmd_start", lambda args: started.append(args) or 0)
    write_intent(True, "s1")

    assert cli.cmd_resume(argparse.Namespace()) == 0

    assert started == [], "resume_on_boot off means the queue is delivered but nothing records"


def test_stop_clears_the_intent_even_when_it_must_kill(home, monkeypatch):
    """A forced stop is a decision: a later boot must not record again."""
    from screen_timeline import cli
    from screen_timeline.daemon import DaemonLock

    write_intent(True, "s1")
    lock = DaemonLock()
    lock.acquire()
    killed: list[int] = []
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append(sig))
    monkeypatch.setattr(cli, "_wait_for_exit", lambda pid, timeout: True)
    real_monotonic = time.monotonic
    monkeypatch.setattr(cli.time, "monotonic", lambda: real_monotonic() + 100)
    try:
        cli.cmd_stop(argparse.Namespace(wait=False, force=True))
    finally:
        lock.release()
    assert read_intent() == {"recording": False, "session_id": ""}
