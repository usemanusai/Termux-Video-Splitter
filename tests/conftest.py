"""Shared fixtures. Run with: python -m pytest tests"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import scenario  # noqa: E402
import screens  # noqa: E402
from screen_timeline.frames import Frame  # noqa: E402


@pytest.fixture()
def home(tmp_path, monkeypatch):
    """Isolated settings, state and data folders."""
    monkeypatch.setenv("SCREEN_TIMELINE_CONFIG", str(tmp_path / "config" / "config.json"))
    monkeypatch.setenv("SCREEN_TIMELINE_STATE_DIR", str(tmp_path / "state"))
    return tmp_path


@pytest.fixture(scope="session")
def scenario_steps():
    return scenario.build()


@pytest.fixture(scope="session")
def scenario_files(tmp_path_factory, scenario_steps):
    """The scripted session as a live-style H.264 stream and as an ordinary recording."""
    folder = tmp_path_factory.mktemp("scenario")
    stream = folder / "stream.h264"
    schedule = folder / "schedule.json"
    recording = folder / "recording.mp4"
    schedule.write_text(json.dumps(scenario.write_h264(scenario_steps, str(stream))))
    scenario.write_mp4(scenario_steps, str(recording))
    return {"stream": stream, "schedule": schedule, "recording": recording, "folder": folder}


def make_frame(image, ts_ms: int) -> Frame:
    height, width = image.shape[:2]
    return Frame(ts_ms, width, height, screens.to_i420(image))


def small(image):
    return screens.shrink(image, 540)


def python() -> str:
    return sys.executable


def child_env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["SCREEN_TIMELINE_CONFIG"] = str(home / "config" / "config.json")
    env["SCREEN_TIMELINE_STATE_DIR"] = str(home / "state")
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return env
