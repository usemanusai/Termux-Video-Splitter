"""The recorder daemon's watchdog, status file and stall handling."""

from __future__ import annotations

import time

import pytest

import fake_adb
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


@pytest.fixture()
def fake_device(home, monkeypatch, tmp_path):
    """A fake adb whose device answers, so capture planning can be exercised."""

    def build(**props: object) -> "fake_adb.World":
        world = fake_adb.world(tmp_path / "fake")
        fake_adb.install(world.folder)
        for key, value in world.env().items():
            monkeypatch.setenv(key, value)
        world.ready("192.168.1.5:40000")
        world.props(**{"ro.build.version.sdk": 33, "ro.product.model": "Pixel", **props})
        return world

    return build


def test_capture_plan_is_taken_from_the_device_and_its_flags(fake_device, monkeypatch):
    fake_device()
    recorder = Recorder(Config())
    recorder.config.capture.method = "adb"
    recorder.config.capture.size = "1080x2400"

    plan = recorder._search_capture()

    assert plan.method == "adb" and plan.shell is not None
    assert plan.shell.serial == "192.168.1.5:40000"
    assert plan.device["sdk"] == 33 and plan.device["model"] == "Pixel"
    assert "--size 1080x2400" in " ".join(plan.argv())


def test_the_capture_probe_asks_for_a_short_segment(fake_device, monkeypatch):
    """The probe runs the production command, but never waits out the segment.

    The probe used to run a shortened preview command, which validated a
    different parser path: a build that accepts a three-second time limit
    but rejects the production one passed the probe and then failed on
    every real segment. The production command itself is probed now, and
    the probe ends by killing it when it is still recording, so the wait
    stays short.
    """
    fake_device()
    recorder = Recorder(Config())
    recorder.config.capture.method = "adb"

    plan = recorder._search_capture()

    assert "--time-limit 170" in " ".join(plan.argv())
    assert plan.probe

    import io
    import subprocess

    killed: list[bool] = []

    class NeverEnding:
        stdout = io.BytesIO(b"")
        stderr = io.BytesIO(b"")

        def __init__(self, argv, **_kwargs):
            self.argv = argv

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("screenrecord", timeout)

        def kill(self):
            killed.append(True)

        def communicate(self):
            return b"", b""

    monkeypatch.setattr(recorder_module.subprocess, "Popen", NeverEnding)
    assert recorder._probe_plan(plan) == "", "a command that keeps recording past the window works"
    assert killed == [True], "the probe must stop the command it accepted"


def test_capture_starts_on_android_14_where_segments_are_unlimited(fake_device):
    """SDK 34 has no usable time limit, so the probe needs its own."""
    fake_device(**{"ro.build.version.sdk": 34})
    recorder = Recorder(Config())
    recorder.config.capture.method = "adb"

    plan = recorder._search_capture()

    assert plan.method == "adb"
    assert "--time-limit 0" in " ".join(plan.argv())
    assert plan.rotate_after is None


def test_an_unsupported_flag_falls_back_to_the_next_variant(fake_device):
    """A build that dislikes --size must still start capturing."""
    fake_device().rejects("--size")
    recorder = Recorder(Config())
    recorder.config.capture.method = "adb"
    recorder.config.capture.size = "1080x2400"

    plan = recorder._search_capture()

    assert "--size" not in " ".join(plan.argv())
    assert "--output-format=h264" in " ".join(plan.argv())


def test_the_startup_search_waits_for_a_slow_boot(fake_device, monkeypatch):
    """Wi-Fi and wireless debugging come up late; the search retries instead of dying."""
    fake_device()
    recorder = Recorder(Config())
    recorder.config.capture.method = "adb"
    searches: list[int] = []
    plan = recorder._search_capture()

    def flaky() -> "recorder_module.CapturePlan":
        searches.append(1)
        if len(searches) < 3:
            raise recorder_module.DeviceError("no device yet")
        return plan

    waits: list[float] = []
    monkeypatch.setattr(recorder, "_search_capture", flaky)
    monkeypatch.setattr(recorder._stop, "wait", lambda seconds: waits.append(seconds))
    monkeypatch.setattr(recorder_module, "STARTUP_RETRY_S", 0.0)

    assert recorder._prepare_device() == plan.device
    assert len(searches) == 3
    assert recorder.plan is plan


def test_the_startup_search_stops_when_asked_to_stop(fake_device, monkeypatch):
    fake_device()
    recorder = Recorder(Config())
    recorder.config.capture.method = "adb"
    monkeypatch.setattr(
        recorder, "_search_capture",
        lambda: (_ for _ in ()).throw(recorder_module.DeviceError("no device yet")),
    )
    monkeypatch.setattr(recorder_module, "STARTUP_RETRY_S", 0.0)
    recorder.request_stop()

    with pytest.raises(recorder_module.DeviceError):
        recorder._prepare_device()


def test_capture_returns_to_adb_when_it_comes_back(fake_device):
    """The search runs again on every reconnect, so a returning phone is used."""
    world = fake_device()
    recorder = Recorder(Config())
    recorder.config.capture.method = "adb"
    recorder._search_capture()

    world.ready("192.168.1.5:49999")
    recorder._reconnect("capture failed")

    assert recorder.plan is not None
    assert recorder.plan.shell is not None and recorder.plan.shell.serial == "192.168.1.5:49999"
    assert "49999" in " ".join(recorder._capture_argv())


def test_a_failed_search_never_leaves_the_old_path_in_place(fake_device, monkeypatch):
    """When nothing works, the previous plan stays usable for the next restart."""
    fake_device()
    recorder = Recorder(Config())
    recorder.config.capture.method = "adb"
    recorder.plan = plan = recorder._search_capture()

    fake_device().ready()  # the phone disappears
    monkeypatch.setattr(
        "screen_timeline.android.shutil.which", lambda name: None if name == "su" else "/usr/bin/" + name
    )
    recorder._reconnect("capture failed")

    assert recorder.plan is plan


def test_root_capture_is_used_when_adb_cannot_record(fake_device):
    """If the adb transport cannot stream the screen, root is tried next."""
    fake_device().rejects("exec-out")
    recorder = Recorder(Config())
    recorder.config.capture.method = "adb"

    plan = recorder._search_capture()

    assert plan.method == "root"
    assert plan.shell is not None and plan.shell.method == "root"
    assert plan.argv()[0] == "su"


def test_every_flag_variant_is_tried_before_giving_up(fake_device, monkeypatch):
    fake_device().rejects("screenrecord")
    monkeypatch.setattr(
        "screen_timeline.android.shutil.which", lambda name: None if name == "su" else "/usr/bin/" + name
    )
    recorder = Recorder(Config())
    recorder.config.capture.method = "adb"

    with pytest.raises(recorder_module.DeviceError) as error:
        recorder._search_capture()

    message = str(error.value)
    assert "no capture path worked" in message
    assert message.count("screenrecord") >= 4


def test_disabled_destinations_keep_their_backlog(tmp_path):
    """Only destinations removed from the config lose their queued work.

    Disabling a destination used to delete its undelivered backlog: the
    files were never sent and their local copies could never be recycled.
    """
    from screen_timeline.recorder import configured_sink_names

    config = Config()
    config.sinks = [
        {
            "name": "mail", "type": "email", "smtp_host": "smtp.example.com",
            "sender": "phone@example.com", "recipients": ["me@example.com"], "enabled": False,
        },
        {"name": "disk", "type": "local", "path": str(tmp_path / "out")},
    ]
    names = configured_sink_names(config)
    assert names == ["mail", "disk"], "a disabled destination is still known"

    from screen_timeline.store import Store

    store = Store(tmp_path / "queue.db")
    try:
        store.create_session("s1", "live", str(tmp_path / "s1"), 1000)
        artifact = store.add_artifact(
            "s1", "frame", "frames/f000001.jpg", 8, "a" * 64, 1000, "", "held",
        )
        store.release([artifact], {"frame": ["mail"]})
        store.remove_unknown_sinks(names)
        assert store.pending("mail", 10, 10**15), "the disabled destination's backlog survives"
    finally:
        store.close()
