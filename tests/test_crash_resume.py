"""A whole crash-and-resume cycle, driven through the real daemon.

The phone is replaced by ``stream_h264.py``. The recorder is killed with
SIGKILL in the middle of a recording the way a dead battery or a reboot
would, and the boot hook's ``resume`` command has to pick everything up:
recover the interrupted session, deliver it, and start a new recording that
names the one it continues.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import scenario
from conftest import ROOT, child_env

STREAMER = str(scenario.__file__).replace("scenario.py", "stream_h264.py")


def write_config(home: Path, stream: Path, schedule: Path) -> None:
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
    folder = tmp_path_factory.mktemp("crashstream")
    stream = folder / "stream.h264"
    schedule = folder / "schedule.json"
    steps = [step for step in scenario.build() if step[0] <= 30_000]
    schedule.write_text(json.dumps(scenario.write_h264(steps, str(stream))), encoding="utf-8")
    return stream, schedule


def test_a_killed_recording_is_recovered_and_resumed(home, short_stream):
    stream, schedule = short_stream
    write_config(home, stream, schedule)

    daemon = subprocess.Popen(
        [sys.executable, "-m", "screen_timeline", "start", "--foreground"],
        cwd=str(ROOT), env=child_env(home), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        wait_for(
            lambda outer, inner: inner.get("phase") == "recording"
            and (inner.get("frames") or {}).get("stored", 0) >= 2,
            home,
        )
        interrupted_id = status(home)["status"]["session_id"]
        # The battery dies here: no SIGTERM, no cleanup, no bundle.
        daemon.send_signal(signal.SIGKILL)
        daemon.wait(timeout=30)

        intent = json.loads(
            (home / "state" / "recording-intent.json").read_text(encoding="utf-8")
        )
        assert intent["recording"] is True, "a killed recorder leaves the resume intent standing"
    finally:
        if daemon.poll() is None:
            daemon.kill()
            daemon.wait(timeout=30)

    # The boot hook runs `resume` after the phone comes back up.
    resumed = cli("resume", home=home)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr

    final = wait_for(
        lambda outer, inner: inner.get("phase") in ("recording", "failed", "stopped")
        and (inner.get("frames") or {}).get("stored", 0) >= 1
        or inner.get("phase") == "failed",
        home,
    )["status"]
    assert final["phase"] == "recording", final
    new_id = final["session_id"]
    assert new_id != interrupted_id

    # The interrupted session was recovered: complete bundle, queued for delivery.
    interrupted_dir = Path(final["session_dir"]).parent / interrupted_id
    manifest = json.loads((interrupted_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["end_reason"] == "interrupted"
    assert manifest["complete"] is False

    # The new recording names the session it continues.
    stopped = cli("stop", "--wait", home=home)
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    new_manifest = json.loads(
        (Path(final["session_dir"]) / "manifest.json").read_text(encoding="utf-8")
    )
    assert new_manifest["resumed_from"] == interrupted_id
    assert new_manifest["end_reason"] == "stopped"
