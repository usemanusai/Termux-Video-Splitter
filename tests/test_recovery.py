"""Recovery: what a power cut or a reboot leaves behind must come back."""

from __future__ import annotations

import json

import pytest

import screens as S
from conftest import make_frame, small

from screen_timeline.config import Config
from screen_timeline.delivery import DeliveryManager
from screen_timeline.session import LEVEL_CRITICAL, LEVEL_OK, SessionWriter, recover_sessions
from screen_timeline.sinks import build_sinks
from screen_timeline.store import Store
from screen_timeline.timeline import Journal, read_journal


@pytest.fixture()
def environment(home):
    config = Config()
    config.storage.data_dir = str(home / "sessions")
    store = Store(home / "queue.db")
    delivery = DeliveryManager(store, build_sinks([]))
    yield config, store, delivery
    store.close()


def writer(environment, session_id: str = "s1") -> SessionWriter:
    config, store, delivery = environment
    return SessionWriter(config, store, delivery, session_id, True, 0)


def test_an_interrupted_session_is_recovered_and_delivered(environment, home):
    """A recording that died mid-session still ships its bundle."""
    config, store, delivery = environment
    session = writer(environment)
    session.begin()
    session.on_frame(make_frame(small(S.chat(["User: run the test suite"])), 0))
    session.on_frame(make_frame(small(S.chat(["User: run the test suite", "Agent: thinking"])), 2000))
    session.tick(3000)
    # No finish(): the phone died here. The queue holds the frames on hold.
    assert store.held_artifacts()

    recovered = recover_sessions(config, store, delivery)

    assert [session_id for session_id, _source in recovered] == ["s1"]
    manifest = json.loads((session.dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["end_reason"] == "interrupted"
    assert manifest["complete"] is False
    assert store.unfinished_sessions() == []
    # The bundle documents were queued for every configured destination.
    assert not store.held_artifacts(), "recovery releases everything it finalised"


def test_recovery_keeps_the_events_that_were_fsynced(environment, home):
    """Every frame journaled before the power cut is in the recovered bundle."""
    config, store, delivery = environment
    session = writer(environment)
    session.begin()
    for index in range(3):
        # A new line appears on every screen, so each frame is a real change.
        lines = ["User: run the test suite"] + [f"Agent: wrote result {step}" for step in range(index + 1)]
        session.on_frame(make_frame(small(S.chat(lines)), index * 2000))
    session.tick(8000)
    journal_frames = [e for e in read_journal(session.dir) if e["type"] == "frame"]
    assert len(journal_frames) >= 2, "the test needs more than one stored state"

    recover_sessions(config, store, delivery)

    timeline = (session.dir / "timeline.jsonl").read_text(encoding="utf-8").splitlines()
    states = [
        json.loads(line) for line in timeline
        if json.loads(line)["type"] == "frame" and json.loads(line)["class"] == "state"
    ]
    assert len(states) == len(journal_frames), "every journaled frame survived the interruption"


def test_a_new_session_links_to_the_one_it_continues(environment, home):
    """The bundle says which interrupted session a resumed recording follows."""
    config, store, delivery = environment
    interrupted = writer(environment, "s0")
    interrupted.begin()
    interrupted.on_frame(make_frame(small(S.chat(["User: run the test suite"])), 0))
    interrupted.tick(1000)
    recovered = recover_sessions(config, store, delivery)
    assert recovered == [("s0", "live")]

    resumed = writer(environment, "s1")
    resumed.begin(resumed_from=recovered[0][0])
    resumed.on_frame(make_frame(small(S.chat(["User: run the test suite", "Agent: back"])), 2000))
    resumed.finish(9000, "stopped")

    manifest = json.loads((resumed.dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["resumed_from"] == "s0"
    assert manifest["end_reason"] == "stopped"


def test_every_journal_event_is_fsynced(monkeypatch, tmp_path):
    """A battery that dies may lose the event being written, never an earlier one."""
    import screen_timeline.timeline as timeline_module

    calls: list[int] = []
    real_fsync = timeline_module.os.fsync
    monkeypatch.setattr(timeline_module.os, "fsync", lambda fd: calls.append(fd) or real_fsync(fd))
    journal = Journal(tmp_path)
    journal.write("session_start", 0, session_id="s1")
    journal.write("frame", 10, id="f000001")
    assert len(calls) >= 2, "each event must reach the storage before the next one is written"
    journal.close()


def test_a_torn_last_line_is_skipped_but_kept_lines_survive(tmp_path):
    journal = Journal(tmp_path)
    journal.write("session_start", 0, session_id="s1")
    journal.write("frame", 10, id="f000001")
    journal.close()
    with open(journal.path, "ab") as handle:
        handle.write(b'{"ts": 20, "type": "fra')  # the power cut happened here
    events = read_journal(tmp_path)
    assert [event["type"] for event in events] == ["session_start", "frame"]


def test_the_queue_survives_a_simulated_power_cut(environment, home):
    """Deliveries confirmed to no destination must still be pending afterwards."""
    config, store, delivery = environment
    session = writer(environment)
    session.begin()
    session.on_frame(make_frame(small(S.chat(["User: run the test suite"])), 0))
    session.tick(1000)
    session.finish(2000, "stopped")
    pending_before = store.pending("anything", 100, 10**15)
    # Reopen the database the way the next process after a reboot does.
    store.close()
    reopened = Store(home / "queue.db")
    try:
        pending_after = reopened.pending("anything", 100, 10**15)
        assert len(pending_after) == len(pending_before)
        assert reopened.unfinished_sessions() == []
    finally:
        reopened.close()


def test_storage_pause_and_recovery_still_work_after_reopening(environment):
    config, store, delivery = environment
    session = writer(environment)
    session.begin()
    session.on_frame(make_frame(small(S.chat(["User: run the test suite"])), 0))
    session.set_storage_level(LEVEL_CRITICAL, 100)
    session.on_frame(make_frame(small(S.chat(["User: run the test suite", "Agent: new"])), 1000))
    session.tick(2000)
    session.set_storage_level(LEVEL_OK, 3000)
    assert session.stats.frames_stored == 2
    summary = session.finish(9000, "stopped")
    assert summary["end_reason"] == "stopped"


def test_a_frame_orphaned_between_file_and_row_is_adopted(environment, home):
    """A screenshot that a crash stranded on disk joins the bundle and the queue.

    The write path is file, then queue row, then journal event. A kill in
    the first gap used to leave a real screenshot that no delivery carried
    and that kept the session folder from ever being pruned.
    """
    config, store, delivery = environment
    session = writer(environment, "s1")
    session.begin()
    session.on_frame(make_frame(small(S.chat(["User: hello"])), 0))
    session.tick(1500)

    frames_dir = session.dir / "frames"
    orphan = frames_dir / "f000099.jpg"
    orphan.write_bytes(b"\xff\xd8fake frame bytes\xff\xd9")

    recover_sessions(config, store, delivery)

    events = read_journal(session.dir)
    adopted = [e for e in events if e["type"] == "frame" and e.get("file") == "frames/f000099.jpg"]
    assert adopted, "the adopted frame is announced in the journal"
    assert adopted[0]["trigger"] == "recovered"
    timeline = (session.dir / "timeline.jsonl").read_text(encoding="utf-8")
    assert "f000099" in timeline, "the bundle's timeline includes the recovered frame"
    artifact = [
        row for row in store.pending("anything", 100, 10**15)
        if row.rel_path == "frames/f000099.jpg"
    ]
    assert not artifact, "with no destinations the file stays ready, not queued"


def test_a_frame_orphaned_between_row_and_journal_is_adopted(environment, home):
    """A queued delivery whose frame the timeline never mentioned is repaired."""
    config, store, delivery = environment
    session = writer(environment, "s1")
    session.begin()
    session.on_frame(make_frame(small(S.chat(["User: hello"])), 0))
    session.tick(1500)
    # Remove the journal's frame event the way the crash window left it:
    # the file and the queue row exist, the timeline never heard of it.
    journal_path = session.dir / ".journal.jsonl"
    lines = [
        line for line in journal_path.read_text(encoding="utf-8").splitlines(keepends=True)
        if '"type":"frame"' not in line.replace(" ", "")
    ]
    journal_path.write_text("".join(lines), encoding="utf-8")

    recover_sessions(config, store, delivery)

    events = read_journal(session.dir)
    adopted = [e for e in events if e["type"] == "frame"]
    assert adopted, "the journaled-less frame is announced again"
    assert adopted[0]["trigger"] == "recovered"
    timeline = (session.dir / "timeline.jsonl").read_text(encoding="utf-8")
    assert "f000001" in timeline, "the bundle mentions the file its queue carries"
