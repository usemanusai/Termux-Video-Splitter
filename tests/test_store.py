"""The durable delivery queue: what may be deleted, and when."""

from __future__ import annotations

from pathlib import Path

import pytest

from screen_timeline.store import Store, retry_delay_s

SINKS = {"frame": ["laptop", "phone"], "doc": ["laptop"]}


@pytest.fixture()
def store(tmp_path):
    data = Store(tmp_path / "queue.db")
    yield data
    data.close()


def add(store: Store, tmp_path: Path, name: str = "frames/f1.jpg", kind: str = "frame", size: int = 10) -> int:
    session_dir = tmp_path / "sessions" / "s1"
    (session_dir / "frames").mkdir(parents=True, exist_ok=True)
    (session_dir / name).write_bytes(b"x" * size)
    try:
        store.create_session("s1", "live", session_dir, 1_000)
    except Exception:
        pass  # a second artifact in the same session reuses the row
    return store.add_artifact("s1", kind, name, size, "d" * 64, 1_000, "caption", "held")


def test_a_held_frame_is_not_delivered_yet(store, tmp_path):
    add(store, tmp_path)
    assert store.pending("laptop", 10, 10**13) == []


def test_release_queues_one_delivery_per_destination(store, tmp_path):
    artifact_id = add(store, tmp_path)
    store.release([artifact_id], SINKS)
    for sink in ("laptop", "phone"):
        pending = store.pending(sink, 10, 10**13)
        assert [item.id for item in pending] == [artifact_id]


def test_documents_only_go_to_destinations_that_accept_them(store, tmp_path):
    artifact_id = add(store, tmp_path, name="README.md", kind="doc")
    store.release([artifact_id], SINKS)
    assert store.pending("laptop", 10, 10**13)
    assert store.pending("phone", 10, 10**13) == []


def test_nothing_is_recycled_until_every_destination_confirms(store, tmp_path):
    artifact_id = add(store, tmp_path)
    store.release([artifact_id], SINKS)
    store.mark_done(artifact_id, "laptop")
    assert store.recyclable() == [], "a file must survive while one destination still needs it"

    store.mark_done(artifact_id, "phone")
    recyclable = store.recyclable()
    assert [identifier for identifier, _ in recyclable] == [artifact_id]


def test_a_permanently_failed_delivery_keeps_the_file(store, tmp_path):
    artifact_id = add(store, tmp_path)
    store.release([artifact_id], SINKS)
    store.mark_done(artifact_id, "laptop")
    store.mark_failed(artifact_id, "phone", "bad token")
    assert store.recyclable() == [], "a failed destination must not cause the file to be deleted"


def test_a_retry_delays_the_next_attempt(store, tmp_path):
    from screen_timeline.h264 import now_ms

    artifact_id = add(store, tmp_path)
    store.release([artifact_id], SINKS)
    store.mark_retry(artifact_id, "laptop", "network down", retry_after_s=60)
    assert store.pending("laptop", 10, now_ms() + 1_000) == [], "a retry must wait its backoff"
    later = store.pending("laptop", 10, now_ms() + 90_000)
    assert [item.id for item in later] == [artifact_id]


def test_dropped_frames_are_never_delivered(store, tmp_path):
    artifact_id = add(store, tmp_path)
    store.release([artifact_id], SINKS)
    paths = store.drop([artifact_id])
    assert paths and paths[0].name == "f1.jpg"
    assert store.pending("laptop", 10, 10**13) == []
    assert store.recyclable() == []


def test_retry_failed_puts_a_delivery_back_in_the_queue(store, tmp_path):
    artifact_id = add(store, tmp_path)
    store.release([artifact_id], SINKS)
    store.mark_failed(artifact_id, "laptop", "bad token")
    assert store.retry_failed() == 1
    assert [item.id for item in store.pending("laptop", 10, 10**13)] == [artifact_id]


def test_removing_a_destination_clears_its_queue_rows(store, tmp_path):
    artifact_id = add(store, tmp_path)
    store.release([artifact_id], SINKS)
    assert store.remove_unknown_sinks(["laptop"]) == 1
    assert store.pending("phone", 10, 10**13) == []
    assert store.pending("laptop", 10, 10**13)


def test_queue_stats_counts_each_destination(store, tmp_path):
    artifact_id = add(store, tmp_path)
    store.release([artifact_id], SINKS)
    store.mark_done(artifact_id, "laptop")
    stats = store.queue_stats()
    assert stats["laptop"]["done"] == 1
    assert stats["phone"]["pending"] == 1


def test_an_unfinished_session_is_reported_for_recovery(store, tmp_path):
    add(store, tmp_path)
    unfinished = store.unfinished_sessions()
    assert [session_id for session_id, *_ in unfinished] == ["s1"]


def test_a_finished_session_stops_being_unfinished(store, tmp_path):
    add(store, tmp_path)
    store.finish_session("s1", 2_000)
    assert store.unfinished_sessions() == []


def test_a_schema_from_another_build_is_refused(tmp_path):
    path = tmp_path / "queue.db"
    first = Store(path)
    first.close()
    import sqlite3

    db = sqlite3.connect(str(path))
    db.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
    db.commit()
    db.close()
    with pytest.raises(RuntimeError, match="schema"):
        Store(path)


def test_retry_backoff_grows_and_is_capped():
    assert retry_delay_s(1) < retry_delay_s(4)
    assert all(retry_delay_s(n) <= 600.0 * 1.2 + 1 for n in range(1, 40))
