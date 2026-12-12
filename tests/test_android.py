"""Device discovery: reaching the phone by whatever path happens to work."""

from __future__ import annotations

import json

import pytest

import fake_adb
from screen_timeline.android import (
    Attempt,
    DeviceError,
    DeviceShell,
    adb_present,
    capture_command_variants,
    candidate_serials,
    find_device,
    known_serials,
    remember_serial,
    summarise_attempts,
)
from screen_timeline.config import CaptureConfig


@pytest.fixture()
def device(home, monkeypatch, tmp_path):
    """A fake adb on PATH, with an empty device world to describe."""

    def build() -> fake_adb.World:
        world = fake_adb.world(tmp_path / "fake")
        fake_adb.install(world.folder)
        for key, value in world.env().items():
            monkeypatch.setenv(key, value)
        return world

    return build


def test_adb_is_found_on_the_path(device):
    assert not adb_present()
    device()
    assert adb_present()


def test_a_dead_configured_serial_falls_through_to_the_announced_port(device):
    """The port changes on every reconnect, so the announced one must be used."""
    device().ready("192.168.1.5:43001").announced("192.168.1.5:44567").connectable("192.168.1.5:44567")

    serial, attempts = find_device("192.168.1.5:11111")

    assert serial == "192.168.1.5:44567"
    assert attempts[0].target == "192.168.1.5:11111"
    assert not attempts[0].ok
    assert attempts[-1].ok and attempts[-1].target == serial
    # The already-connected port is still a candidate, just a later one.
    assert "192.168.1.5:43001" in candidate_serials("192.168.1.5:11111")


def test_an_unreachable_device_reports_every_path_it_tried(device):
    device().ready()

    with pytest.raises(DeviceError) as error:
        find_device("192.168.1.5:11111")

    message = str(error.value)
    assert "192.168.1.5:11111" in message
    assert "localhost:5555" in message
    assert "Every path was tried" in message


def test_a_serial_that_is_listed_but_does_not_answer_is_skipped(device):
    """A remembered port that is now dead must not be trusted just because it is listed."""
    device().ready("192.168.1.5:40000").silent("192.168.1.5:40000").connectable("192.168.1.5:41000").announced(
        "192.168.1.5:41000"
    )
    from screen_timeline.android import remember_serial

    remember_serial("192.168.1.5:40000")

    serial, attempts = find_device("")

    assert attempts[0].target == "192.168.1.5:40000"
    assert attempts[0].outcome == "is listed but does not answer"
    assert serial == "192.168.1.5:41000"


def test_an_unauthorized_device_is_explained(device):
    device().unauthorized("192.168.1.5:40000")

    with pytest.raises(DeviceError) as error:
        find_device("")

    assert "unauthorized" in str(error.value)
    assert "accept the debugging prompt" in str(error.value)


def test_the_working_serial_is_remembered_first(home):
    remember_serial("192.168.1.5:41000")
    remember_serial("192.168.1.5:42000")
    assert known_serials() == ["192.168.1.5:42000", "192.168.1.5:41000"]
    remember_serial("192.168.1.5:41000")
    assert known_serials() == ["192.168.1.5:41000", "192.168.1.5:42000"]
    for index in range(8):
        remember_serial(f"192.168.1.5:9{index}000")
    assert len(known_serials()) == 4
    assert json.loads((home / "state" / "adb-device.json").read_text(encoding="utf-8"))["serials"]


def test_remembered_serials_are_tried_before_discovery(device, home):
    remember_serial("192.168.1.5:41234")
    device()

    assert candidate_serials("")[:3] == ["192.168.1.5:41234", "localhost:5555", "127.0.0.1:5555"]


def test_localhost_is_preferred_over_another_connected_device(device):
    device().ready("emulator-5554", "192.168.1.5:41234")

    assert candidate_serials("192.168.1.5:41234") == ["192.168.1.5:41234", "localhost:5555", "127.0.0.1:5555",
                                                       "emulator-5554"]


def test_attempts_are_summarised_for_the_user():
    message = summarise_attempts([Attempt("localhost:5555", "is not a connected device")])
    assert "localhost:5555" in message
    assert "Wireless debugging" in message
    assert summarise_attempts([]).startswith("ADB found no device")


def test_capture_command_variants_degrade_flag_by_flag():
    capture = CaptureConfig()
    capture.size = "1080x2400"
    capture.bit_rate = 8_000_000
    variants = capture_command_variants(capture, 180)

    assert variants[0] == "screenrecord --output-format=h264 --bit-rate 8000000 --time-limit 180 --size 1080x2400 -"
    assert "--size" not in variants[1]
    assert "--bit-rate" not in variants[2]
    assert len(variants) == len(set(variants)) == 4


def test_a_root_shell_is_not_usable_without_su(monkeypatch):
    monkeypatch.setattr("screen_timeline.android.shutil.which", lambda name: None)
    assert not DeviceShell("root").usable()


def test_a_probe_distinguishes_a_live_device_from_a_listed_one(device):
    world = device().ready("192.168.1.5:40000").silent("192.168.1.5:40000").ready("192.168.1.5:40001")
    assert not DeviceShell("adb", "192.168.1.5:40000").usable()
    assert DeviceShell("adb", "192.168.1.5:40001").usable()
    calls = world.recorded()
    assert any("192.168.1.5:40000" in call for call in calls)
    assert any("192.168.1.5:40001" in call for call in calls)


def test_a_device_that_rejects_exec_out_but_answers_shell_is_found(device):
    """A restricted exec-out transport must not hide a working device."""
    from screen_timeline.android import DeviceShell, find_device

    device().ready("192.168.1.5:41234").rejects("exec-out")

    serial, _attempts = find_device("192.168.1.5:41234")

    assert serial == "192.168.1.5:41234", "the shell transport proves the device is alive"
    assert DeviceShell("adb", serial).usable()
