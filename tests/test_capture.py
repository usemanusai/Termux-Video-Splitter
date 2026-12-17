from __future__ import annotations

import json
import pytest
import random
import sys
import time

import scenario
import screens as S
from conftest import small

from screen_timeline.capture import NO_FRAME, FileCapture, FrameQueue, LiveCapture, probe_video
from screen_timeline.frames import Frame
from screen_timeline.h264 import PictureScanner
from stream_h264 import split_access_units

STREAMER = str(scenario.__file__).replace("scenario.py", "stream_h264.py")


def collect(frames: FrameQueue, seconds: float) -> list[Frame]:
    got: list[Frame] = []
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        item = frames.get(0.05)
        if isinstance(item, Frame):
            got.append(item)
    return got


def test_picture_scanner_is_independent_of_chunking(scenario_files):
    data = scenario_files["stream"].read_bytes()
    expected = len(split_access_units(data))
    assert expected == 94
    for size in (1, 2, 3, 4, 5, 7, 1000, len(data)):
        scanner = PictureScanner()
        assert sum(scanner.feed(data[i : i + size]) for i in range(0, len(data), size)) == expected
    rng = random.Random(7)
    for _ in range(5):
        scanner, position, count = PictureScanner(), 0, 0
        while position < len(data):
            size = rng.randint(1, 5000)
            count += scanner.feed(data[position : position + size])
            position += size
        assert count == expected


def test_sparse_live_stream_is_decoded_without_waiting_for_the_next_frame(tmp_path):
    """The last frame before an idle period must come out promptly, with its arrival time."""
    a = small(S.chat(["one"]))
    b = small(S.chat(["one", "two"]))
    c = small(S.chat(["one", "two", "three"]))
    steps = [(0, a), (1500, b), (3000, c)]
    stream = tmp_path / "s.h264"
    schedule = tmp_path / "s.json"
    schedule.write_text(json.dumps(scenario.write_h264(steps, str(stream))))
    frames = FrameQueue(8, drop_oldest=True)
    capture = LiveCapture(lambda: [sys.executable, STREAMER, str(stream), str(schedule)], frames, 60, None)
    started = time.time() * 1000
    capture.start()
    try:
        arrivals: list[tuple[float, Frame]] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and len(arrivals) < 3:
            item = frames.get(0.02)
            if isinstance(item, Frame):
                arrivals.append((time.time() * 1000, item))
        assert len(arrivals) == 3
        for (seen_ms, frame), (due_ms, _) in zip(arrivals, steps, strict=False):
            # Stamped when the bytes arrived, available well before the next frame is sent.
            assert abs((frame.ts_ms - started) - due_ms) < 400
            assert seen_ms - frame.ts_ms < 500
        assert (arrivals[0][1].width, arrivals[0][1].height) == (540, 1200)
        assert not capture.in_flight()
        assert capture.state == "running"
    finally:
        capture.stop()


def test_rotation_overlaps_segments_without_a_gap(tmp_path):
    images = [small(S.chat([f"line {n}" for n in range(k + 1)])) for k in range(14)]
    steps = [(k * 1000, image) for k, image in enumerate(images)]
    stream = tmp_path / "r.h264"
    schedule = tmp_path / "r.json"
    schedule.write_text(json.dumps(scenario.write_h264(steps, str(stream), all_intra=True)))
    epoch = tmp_path / "epoch"
    frames = FrameQueue(64, drop_oldest=True)
    argv = [sys.executable, STREAMER, str(stream), str(schedule), "--limit", "6", "--epoch", str(epoch)]
    capture = LiveCapture(lambda: list(argv), frames, 60, rotate_after_s=4.5)
    capture.start()
    try:
        got = collect(frames, 12.5)
    finally:
        capture.stop()
    assert capture.segments_started >= 3
    assert capture.gaps.empty()
    assert len({frame.segment for frame in got}) >= 3
    # Every second of the script was seen: distinct content keeps arriving across segment changes.
    stamps = sorted(frame.ts_ms for frame in got)
    assert max(b - a for a, b in zip(stamps, stamps[1:], strict=False)) < 1600


def test_failed_capture_is_retried_and_the_gap_is_reported(tmp_path):
    a = small(S.chat(["one"]))
    stream = tmp_path / "f.h264"
    schedule = tmp_path / "f.json"
    schedule.write_text(json.dumps(scenario.write_h264([(0, a)], str(stream))))
    flag = tmp_path / "ready"
    script = tmp_path / "source.py"
    script.write_text(
        "import os, sys, subprocess\n"
        f"if not os.path.exists({str(flag)!r}):\n"
        "    sys.stderr.write('error: device offline\\n'); sys.exit(1)\n"
        f"sys.exit(subprocess.call([sys.executable, {STREAMER!r}, {str(stream)!r}, {str(schedule)!r}]))\n"
    )
    failures: list[str] = []
    frames = FrameQueue(8, drop_oldest=True)
    capture = LiveCapture(lambda: [sys.executable, str(script)], frames, 60, None, on_failure=failures.append)
    capture.start()
    try:
        time.sleep(2.5)
        assert capture.state == "reconnecting"
        assert "device offline" in capture.last_error
        flag.write_text("1")
        got = collect(frames, 9.0)
        assert len(got) == 1
        gap = capture.gaps.get(timeout=2)
        assert "device offline" in gap.reason and gap.end_ms > gap.start_ms
        assert capture.state == "running"
        assert failures
    finally:
        capture.stop()


def test_file_capture_reports_presentation_times(scenario_files):
    info, timeline = probe_video(str(scenario_files["recording"]))
    assert (info.width, info.height) == (540, 1200)
    assert info.frame_count == 47 * 30
    assert timeline[0] == 0 and timeline[30] == 1000
    frames = FrameQueue(4, drop_oldest=False)
    capture = FileCapture(str(scenario_files["recording"]), frames)
    capture.start()
    count, last = 0, -1
    while True:
        item = frames.get(5.0)
        if item is None:
            break
        assert item is not NO_FRAME
        assert item.ts_ms > last
        last = item.ts_ms
        count += 1
    capture.stop()
    assert capture.error is None
    assert count == info.frame_count


def test_file_capture_rejects_a_file_without_video(tmp_path):
    import pytest

    from screen_timeline.capture import CaptureError

    bogus = tmp_path / "notes.mp4"
    bogus.write_bytes(b"this is not a video")
    with pytest.raises(CaptureError):
        FileCapture(str(bogus), FrameQueue(4, drop_oldest=False))


def test_probe_video_interpolates_unreadable_timestamps(monkeypatch):
    """A frame without a readable pts keeps its place in the timeline."""
    from screen_timeline import capture as capture_module

    facts = {"width": "64", "height": "64", "avg_frame_rate": "30/1", "duration": "0.2"}

    def fake_run(*_args, **_kwargs):
        import subprocess
        return subprocess.CompletedProcess([], 0, "\n".join(f"{k}={v}" for k, v in facts.items()), "")

    monkeypatch.setattr(capture_module.subprocess, "run", fake_run)

    class FakeStdout:
        def __init__(self):
            self.lines = ["0.000,0.000,K", "N/A,N/A,K", "0.100,0.066,K"]

        def readline(self):
            return self.lines.pop(0) if self.lines else ""

        def __iter__(self):
            return self

        def __next__(self):
            if not self.lines:
                raise StopIteration
            return self.lines.pop(0)

    class FakeProcess:
        stdout = FakeStdout()

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    monkeypatch.setattr(capture_module.subprocess, "Popen", lambda *a, **k: FakeProcess())
    monkeypatch.setattr(capture_module, "_terminate", lambda *a, **k: None)

    info, timeline = capture_module.probe_video("whatever.mp4")

    assert info.frame_count == 3
    assert timeline == [0, 50, 100], "the frame without a pts sits between its neighbours"


def test_probe_video_interpolates_in_seconds_not_milliseconds(monkeypatch):
    """Trailing and leading unreadable stamps must interpolate in ffprobe's unit."""
    from screen_timeline import capture as capture_module

    facts = {"width": "64", "height": "64", "avg_frame_rate": "30/1", "duration": "0.2"}

    def fake_run(*_args, **_kwargs):
        import subprocess
        return subprocess.CompletedProcess([], 0, "\n".join(f"{k}={v}" for k, v in facts.items()), "")

    monkeypatch.setattr(capture_module.subprocess, "run", fake_run)

    class FakeStdout:
        def __init__(self):
            # The first and last frames have no readable pts: both fallbacks run.
            self.lines = ["N/A,N/A,K", "0.000,0.000,K", "0.100,0.100,K", "N/A,N/A,K"]

        def readline(self):
            return self.lines.pop(0) if self.lines else ""

        def __iter__(self):
            return self

        def __next__(self):
            if not self.lines:
                raise StopIteration
            return self.lines.pop(0)

    class FakeProcess:
        stdout = FakeStdout()

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    monkeypatch.setattr(capture_module.subprocess, "Popen", lambda *a, **k: FakeProcess())
    monkeypatch.setattr(capture_module, "_terminate", lambda *a, **k: None)

    info, timeline = capture_module.probe_video("whatever.mp4")

    # One frame step is 33 ms, not 33 seconds: the filled values sit one step
    # outside the readable range instead of hours away.
    assert timeline == [-33, 0, 100, 133]
    assert info.duration_ms == 166


def test_probe_video_gives_up_on_a_hung_index(monkeypatch):
    """ffprobe hanging on the frame index must not hang the import for ever."""
    import time as time_module

    from screen_timeline import capture as capture_module
    from screen_timeline.capture import CaptureError

    def fake_run(*_args, **_kwargs):
        import subprocess
        return subprocess.CompletedProcess([], 0, "width=64\nheight=64\navg_frame_rate=30/1\nduration=100", "")

    monkeypatch.setattr(capture_module.subprocess, "run", fake_run)

    class SlowStdout:
        def readline(self):
            time_module.sleep(0.02)
            return "1.0,1.0,K\n"

        def __iter__(self):
            return self

        def __next__(self):
            time_module.sleep(0.02)
            return "1.0,1.0,K\n"

    class FakeProcess:
        stdout = SlowStdout()

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            pass

    monkeypatch.setattr(capture_module.subprocess, "Popen", lambda *a, **k: FakeProcess())
    monkeypatch.setattr(capture_module, "_terminate", lambda *a, **k: None)
    monkeypatch.setattr(capture_module, "PACKET_READ_TIMEOUT_S", 0.1)

    with pytest.raises(CaptureError) as error:
        capture_module.probe_video("whatever.mp4")

    assert "took longer than" in str(error.value)
