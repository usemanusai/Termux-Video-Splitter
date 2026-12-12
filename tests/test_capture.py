from __future__ import annotations

import json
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
        for (seen_ms, frame), (due_ms, _) in zip(arrivals, steps):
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
    assert max(b - a for a, b in zip(stamps, stamps[1:])) < 1600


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
