"""The recorder daemon's watchdog, status file and stall handling."""

from __future__ import annotations

import time

import pytest

from screen_timeline import recorder as recorder_module
from screen_timeline.config import Config
from screen_timeline.daemon import read_status
from screen_timeline.recorder import STALL_LIMIT_S, Recorder


@pytest.fixture()
def stopped_recorder(home):
    """A recorder whose watchdog is stopped again even if a test leaves it running."""
    made: list[Recorder] = []

    def build() -> Recorder:
        instance = Recorder(Config())
        made.append(instance)
        return instance

    yield build
    for instance in made:
        instance._watchdog_stop.set()
        if instance._watchdog.is_alive():
            instance._watchdog.join(timeout=5.0)


def test_watchdog_survives_a_recording_pass(stopped_recorder):
    """The watchdog must keep publishing status while a recording is in progress."""
    recorder = stopped_recorder()
    recorder.phase = "recording"
    recorder._watchdog.start()

    time.sleep(1.6)

    assert recorder._watchdog.is_alive(), "the watchdog thread died during a recording"
    status = read_status()
    assert status is not None
    assert status["phase"] == "recording"


def test_watchdog_keeps_running_over_several_passes(stopped_recorder):
    """A pass that raises must not end the watchdog; it has to keep beating the file."""
    recorder = stopped_recorder()
    recorder.phase = "recording"
    recorder._watchdog.start()

    time.sleep(1.2)
    first = read_status()
    time.sleep(2.2)
    second = read_status()

    assert recorder._watchdog.is_alive()
    assert first is not None and second is not None
    assert second["updated_ms"] >= first["updated_ms"]


def test_stalled_recorder_is_terminated(stopped_recorder, monkeypatch):
    """A processing loop that stops beating is killed, so the next start recovers it."""
    recorder = stopped_recorder()
    recorder.phase = "recording"
    killed: list[int] = []

    def fake_kill(pid: int, sig: int) -> None:
        killed.append(sig)

    monkeypatch.setattr(recorder_module.os, "kill", fake_kill)
    # Pretend the processing loop has not beaten for longer than the limit.
    recorder._heartbeat = time.monotonic() - STALL_LIMIT_S - 1.0
    recorder._watchdog.start()

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not killed:
        time.sleep(0.05)

    assert killed, "a stalled processing loop must be terminated"
    assert recorder.phase == "failed"
    assert "stalled" in recorder.error
    status = read_status()
    assert status is not None and status["phase"] == "failed"


def test_stall_limit_leaves_room_for_a_slow_phone():
    """The limit must be well above the loop's normal 50 ms wake-up."""
    assert STALL_LIMIT_S >= 10.0


def test_reconnect_switches_capture_to_the_new_wireless_port(stopped_recorder, monkeypatch):
    """Wireless debugging hands out a new port, so the capture must follow it."""
    recorder = stopped_recorder()
    recorder.config.capture.method = "adb"
    recorder.config.capture.adb_serial = "192.168.1.5:5555"
    shell = recorder_module.DeviceShell("adb", "192.168.1.5:5555")
    recorder.shell = shell
    monkeypatch.setattr(recorder_module, "resolve_serial", lambda configured: "192.168.1.5:43211")

    recorder._reconnect("capture failed")

    assert shell.serial == "192.168.1.5:43211"
    assert shell.argv("screenrecord -", binary=True) == [
        "adb", "-s", "192.168.1.5:43211", "exec-out", "screenrecord -",
    ]


def test_reconnect_keeps_the_serial_when_the_device_is_unreachable(stopped_recorder, monkeypatch):
    recorder = stopped_recorder()
    recorder.config.capture.method = "adb"
    shell = recorder_module.DeviceShell("adb", "192.168.1.5:5555")
    recorder.shell = shell

    def fail(configured: str) -> str:
        raise recorder_module.DeviceError("not connected")

    monkeypatch.setattr(recorder_module, "resolve_serial", fail)
    recorder._reconnect("capture failed")

    assert shell.serial == "192.168.1.5:5555"
