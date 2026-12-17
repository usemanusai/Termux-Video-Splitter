"""The delivery workers: batching, pauses and the flush request."""

from __future__ import annotations

import hashlib
import time

from screen_timeline.delivery import DeliveryManager
from screen_timeline.sinks import Result, Sink
from screen_timeline.store import Store


class SlowBatchSink(Sink):
    """A destination that keeps partial batches waiting for the batch age."""

    type_name = "slow"
    label = "slow test destination"

    def __init__(self, name: str = "slow"):
        super().__init__({"name": name, "type": "slow"})
        self.batch_size = 10
        self.min_batch_age_s = 60.0
        self.batches: list[list[int]] = []

    def send(self, items):
        self.batches.append([item.id for item in items])
        return {item.id: Result(True) for item in items}

    def check(self):
        return "ok"


def _queue_frame(store: Store, session: str, index: int) -> int:
    artifact_id = store.add_artifact(
        session, "frame", f"frames/f{index:06d}.jpg", 16,
        hashlib.sha256(f"frame-{index}".encode()).hexdigest(), 1000 + index, "", "held",
    )
    store.release([artifact_id], {"frame": ["slow"]})
    return artifact_id


def test_a_flush_is_spent_by_the_batch_it_lets_through(tmp_path):
    """One flush lets one partial batch out; batching resumes after it.

    A flush that stayed set for ever would silently disable batching for
    the rest of the run, and the email destination would mail one frame
    per message from then on.
    """
    store = Store(tmp_path / "queue.db")
    store.create_session("s1", "live", str(tmp_path / "s1"), 1000)
    sink = SlowBatchSink()
    manager = DeliveryManager(store, [sink])
    manager.start()
    try:
        _queue_frame(store, "s1", 1)
        _queue_frame(store, "s1", 2)
        manager.flush()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not sink.batches:
            time.sleep(0.05)
        assert sink.batches, "the flush lets a partial batch through without the batch age"

        _queue_frame(store, "s1", 3)
        _queue_frame(store, "s1", 4)
        time.sleep(2.0)
        assert len(sink.batches) == 1, "a spent flush must not keep exempting later partial batches"
    finally:
        manager.stop()
        store.close()
