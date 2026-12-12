"""The journal-to-bundle step: what the finished bundle says."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from screen_timeline.timeline import (
    Journal,
    build_timeline,
    duration_label,
    offset_label,
    read_journal,
    write_bundle_docs,
)

ORIGIN = 1_700_000_000_000


def write_journal(folder: Path, events: list[dict]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".journal.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )


def live_events(screen_at_end: bool = True) -> list[dict]:
    """Two settled states, a touch and an end event carrying the screen size."""
    events = [
        {"ts": ORIGIN, "type": "session_start", "session_id": "s1", "source": "live",
         "image_format": "jpg", "detection": {"settle_ms": 400, "tap_effect_ms": 1500},
         "device": {"model": "test"}, "touch_log": "available"},
        {"ts": ORIGIN + 10, "type": "frame", "id": "f000001", "file": "frames/f000001.jpg",
         "trigger": "initial", "change": 1.0, "box": None, "width": 540, "height": 1200, "bytes": 100},
        {"ts": ORIGIN + 3010, "type": "frame", "id": "f000002", "file": "frames/f000002.jpg",
         "trigger": "settled", "change": 0.01, "box": [0.1, 0.2, 0.5, 0.3], "width": 540,
         "height": 1200, "bytes": 120},
        # The change that produced f000002 started at 3010 and stored one frame.
        {"ts": ORIGIN + 3010, "type": "motion", "start": ORIGIN + 3010, "end": ORIGIN + 3010,
         "peak": 0.01, "stored": 1},
        {"ts": ORIGIN + 3100, "type": "touch", "gesture": "tap", "down": ORIGIN + 3100,
         "up": ORIGIN + 3180, "x": 0.5, "y": 0.4, "x_end": 0.5, "y_end": 0.4},
        {"ts": ORIGIN + 9000, "type": "session_end", "reason": "stopped"},
    ]
    if screen_at_end:
        events[-1]["screen"] = {"width": 540, "height": 1200}
    return events


def test_screen_size_survives_when_only_the_end_event_knows_it(tmp_path):
    """A live session learns its screen size after the start event was written."""
    write_journal(tmp_path, live_events())
    summary, _ = build_timeline(read_journal(tmp_path), 1500)
    assert summary["screen"] == {"width": 540, "height": 1200}


def test_screen_size_absent_stays_none(tmp_path):
    write_journal(tmp_path, live_events(screen_at_end=False))
    summary, _ = build_timeline(read_journal(tmp_path), 1500)
    assert summary["screen"] is None


def test_session_metadata_comes_from_the_start_event(tmp_path):
    write_journal(tmp_path, live_events())
    summary, _ = build_timeline(read_journal(tmp_path), 1500)
    assert summary["session_id"] == "s1"
    assert summary["source"] == "live"
    assert summary["device"] == {"model": "test"}
    assert summary["touch_log"] == "available"
    assert summary["complete"] is True
    assert summary["end_reason"] == "stopped"
    assert summary["duration_ms"] == 9000


def test_dwell_counts_to_the_end_of_the_session(tmp_path):
    write_journal(tmp_path, live_events())
    _, timeline = build_timeline(read_journal(tmp_path), 1500)
    states = [record for record in timeline if record["type"] == "frame"]
    assert [state["class"] for state in states] == ["state", "state"]
    # The first state holds from 10 ms until the next change begins at 3010 ms.
    assert states[0]["dwell_ms"] == 3000
    # The last state is still on screen when the session ends at 9000 ms.
    assert states[1]["dwell_ms"] == 5990


def test_interrupted_session_is_marked_incomplete(tmp_path):
    events = live_events()
    events.pop()  # a crash leaves no session_end
    write_journal(tmp_path, events)
    summary, _ = build_timeline(read_journal(events and tmp_path), 1500)
    assert summary["complete"] is False
    assert summary["end_reason"] == "interrupted"


def test_journal_skips_a_torn_last_line(tmp_path):
    write_journal(tmp_path, live_events())
    with open(tmp_path / ".journal.jsonl", "a", encoding="utf-8") as handle:
        handle.write('{"ts": 1, "type": "fra')
    events = read_journal(tmp_path)
    assert events, "the good records must still load"
    assert events[-1]["type"] == "session_end"


def test_journal_round_trips_through_the_writer(tmp_path):
    journal = Journal(tmp_path)
    journal.write("session_start", ORIGIN, session_id="s2", source="live")
    journal.write("frame", ORIGIN + 5, id="f000001")
    journal.close()
    events = read_journal(tmp_path)
    assert [event["type"] for event in events] == ["session_start", "frame"]
    assert events[1]["ts"] == ORIGIN + 5


def test_bundle_documents_are_written_together(tmp_path):
    write_journal(tmp_path, live_events())
    summary, written = write_bundle_docs(tmp_path, 1500)
    names = sorted(path.name for path in written)
    assert names == ["README.md", "TIMELINE.md", "manifest.json", "timeline.jsonl"]
    for name in names:
        assert (tmp_path / name).stat().st_size > 0, f"{name} is empty"
    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == summary["schema"]
    assert "540" in (tmp_path / "README.md").read_text(encoding="utf-8")


def test_timeline_jsonl_holds_one_record_per_line(tmp_path):
    write_journal(tmp_path, live_events())
    write_bundle_docs(tmp_path, 1500)
    lines = (tmp_path / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
    assert lines
    for line in lines:
        record = json.loads(line)
        assert "t_ms" in record and "type" in record


def test_bundle_without_a_start_event_is_rejected(tmp_path):
    write_journal(tmp_path, [{"ts": ORIGIN, "type": "frame", "id": "f000001"}])
    with pytest.raises(ValueError):
        write_bundle_docs(tmp_path, 1500)


def test_offset_and_duration_labels_are_millisecond_precise():
    assert offset_label(0) == "+00:00:00.000"
    assert offset_label(3_723_456) == "+01:02:03.456"
    assert duration_label(15) == "15 ms"
    assert duration_label(2500) == "2.5 s"
    assert duration_label(90_000) == "1 min 30 s"
    assert duration_label(3_600_000) == "1 h 0 min"


def test_dwell_and_changing_match_a_bruteforce_scan():
    """Thousands of spans must not change what any frame reports."""
    import random

    from screen_timeline.timeline import MIN_ACTIVITY_MS, build_timeline

    rng = random.Random(7)
    journal: list[dict] = [{"ts": 0, "type": "session_start", "source": "live"}]
    ts = 1_000
    spans: list[tuple[int, int]] = []
    while ts < 4_000_000:
        length = rng.choice((MIN_ACTIVITY_MS, 5_000, 60_000))
        spans.append((ts, ts + length))
        journal.append({"ts": ts, "type": "motion", "start": ts, "end": ts + length, "stored": 0})
        ts += length + rng.randint(20_000, 200_000)
    frames = [rng.randint(1_000, 4_000_000) for _ in range(2_000)]
    for i, frame_ts in enumerate(sorted(frames)):
        journal.append(
            {"ts": frame_ts, "type": "frame", "id": f"f{i}", "file": f"{i}.jpg", "trigger": "settled",
             "change": 0.0, "bytes": 1}
        )
    journal.append({"ts": 5_000_000, "type": "session_end"})

    bundle, _rows = build_timeline(journal, 0)

    state_frames = [row for row in _rows if row["type"] == "frame" and row["class"] == "state"]
    assert len(state_frames) == len(frames)
    for row in state_frames:
        ts_ms = row["t_ms"]
        expected_dwell = next(
            (start - ts_ms for start, _end in spans if start > ts_ms), 5_000_000 - ts_ms
        )
        expected_changing = next(
            (ts_ms - start for start, end in spans if start <= ts_ms <= end), 0
        )
        assert row["dwell_ms"] == expected_dwell
        assert row["changing_ms"] == expected_changing
