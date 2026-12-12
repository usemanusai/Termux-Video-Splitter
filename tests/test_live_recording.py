"""A whole live recording, driven through the real daemon and its menu commands.

The phone is replaced by ``stream_h264.py`` as the capture command, which plays
a prepared H.264 stream at the pace the real screen encoder would. A live
capture never ends on its own, so these tests stop it the way the menu does.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
import scenario
from conftest import ROOT, child_env

STREAMER = str(scenario.__file__).replace("scenario.py", "stream_h264.py")


def write_config(home: Path, stream: Path, schedule: Path) -> None:
    """Record from the scripted stream instead of a phone."""
    config = {
        "capture": {
            "method": "command",
            "command": [sys.executable, STREAMER, str(stream), str(schedule)],
            "log_touch_events": False,
            "show_touches": False,
        },
        "storage": {"data_dir": str(home / "sessions")},
        "detection": {"burst_interval_ms": 1000},
    }
    target = home / "config" / "config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(config), encoding="utf-8")


def cli(*arguments: str, home: Path, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "screen_timeline", *arguments],
        cwd=str(ROOT), env=child_env(home), capture_output=True, text=True, timeout=timeout,
    )


def status(home: Path) -> dict:
    result = cli("status", "--json", home=home)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def wait_for(predicate, home: Path, seconds: float = 60.0):
    """Poll the recorder status until the predicate holds."""
    deadline = time.monotonic() + seconds
    last: dict = {}
    while time.monotonic() < deadline:
        last = status(home)
        payload = last.get("status") or {}
        if predicate(last, payload):
            return last
        time.sleep(0.4)
    raise AssertionError(f"condition not reached within {seconds:.0f} s, last status was {last}")


@pytest.fixture(scope="module")
def short_stream(tmp_path_factory):
    """The first ten seconds of the scripted session, as a live-style stream."""
    folder = tmp_path_factory.mktemp("livestream")
    stream = folder / "stream.h264"
    schedule = folder / "schedule.json"
    steps = [step for step in scenario.build() if step[0] <= 10_000]
    schedule.write_text(json.dumps(scenario.write_h264(steps, str(stream))), encoding="utf-8")
    return stream, schedule


def test_a_live_recording_produces_a_complete_bundle(home, short_stream):
    stream, schedule = short_stream
    write_config(home, stream, schedule)

    daemon = subprocess.Popen(
        [sys.executable, "-m", "screen_timeline", "start", "--foreground"],
        cwd=str(ROOT), env=child_env(home), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        # Wait until the first screen states have actually been stored, so the
        # assertions below see more than an empty session.
        wait_for(
            lambda outer, inner: inner.get("phase") == "recording"
            and (inner.get("frames") or {}).get("stored", 0) >= 2,
            home,
        )
        stopped = cli("stop", home=home)
        assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        daemon.wait(timeout=120)
    finally:
        if daemon.poll() is None:
            daemon.kill()
            daemon.wait(timeout=30)

    final = status(home)["status"]
    assert final["phase"] == "stopped", final
    assert final["error"] == ""

    session_dir = Path(final["session_dir"])
    for name in ("README.md", "TIMELINE.md", "timeline.jsonl", "manifest.json"):
        assert (session_dir / name).is_file(), f"{name} is missing from the bundle"

    manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["source"] == "live"
    assert manifest["complete"] is True
    assert manifest["end_reason"] == "stopped"
    assert manifest["screen"] == {"width": 540, "height": 1200}

    counts = manifest["counts"]
    assert counts["frames"] >= 2
    frames = sorted((session_dir / "frames").glob("*.jpg"))
    assert len(frames) == counts["frames"]
    assert all(frame.stat().st_size > 0 for frame in frames)

    records = [
        json.loads(line)
        for line in (session_dir / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert any(record["type"] == "frame" for record in records)
    offsets = [record["t_ms"] for record in records]
    assert offsets == sorted(offsets), "the timeline is chronological"
    # Offsets count from the start of the session; the first frame arrives a
    # few milliseconds later, when the encoder has produced it.
    assert 0 <= offsets[0] < 2000
    assert offsets[-1] <= manifest["duration_ms"]

    readme = (session_dir / "README.md").read_text(encoding="utf-8")
    assert "540" in readme and "1200" in readme, "the README states the screen size it observed"


def test_the_menu_can_see_what_is_happening_while_recording(home, short_stream):
    stream, schedule = short_stream
    write_config(home, stream, schedule)

    daemon = subprocess.Popen(
        [sys.executable, "-m", "screen_timeline", "start", "--foreground"],
        cwd=str(ROOT), env=child_env(home), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        report = wait_for(
            lambda outer, inner: inner.get("phase") == "recording"
            and (inner.get("frames") or {}).get("stored", 0) >= 1,
            home,
        )
        assert report["running"] is True
        inner = report["status"]
        assert inner["capture"]["state"] == "running", inner.get("capture")
        assert inner["storage"]["level"] in ("ok", "pressure", "critical")
        assert inner["session_dir"]

        # The human-readable status must not crash on a live session either.
        plain = cli("status", home=home)
        assert plain.returncode == 0
        assert "RECORDING" in plain.stdout

        assert cli("stop", home=home).returncode == 0
        daemon.wait(timeout=120)
    finally:
        if daemon.poll() is None:
            daemon.kill()
            daemon.wait(timeout=30)


def test_start_reports_a_missing_capture_command(home, tmp_path):
    """When nothing can capture, the menu must say why instead of doing nothing."""
    missing = tmp_path / "not-a-real-program"
    config = {"capture": {"method": "command", "command": [str(missing)]}}
    target = home / "config" / "config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(config), encoding="utf-8")

    result = cli("start", "--foreground", home=home, timeout=90)

    assert result.returncode != 0
    assert missing.name in result.stdout + result.stderr


def test_stop_without_a_recording_is_harmless(home):
    result = cli("stop", home=home)
    assert result.returncode == 0
    assert "No recording is running" in result.stdout
