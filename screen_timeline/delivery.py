"""Delivery workers: one thread per destination, fed by the durable queue."""

from __future__ import annotations

import json
import logging
import threading
import time

from .h264 import now_ms
from .sinks import Result, Sink, SinkUnavailable
from .store import Artifact, Store

log = logging.getLogger("screen_timeline.delivery")


class DeliveryManager:
    """Runs every destination independently so a slow one never blocks the rest."""

    def __init__(self, store: Store, sinks: list[Sink]):
        self._store = store
        self.sinks = sinks
        self._stop = threading.Event()
        self._flush = threading.Event()
        self._wake = {sink.name: threading.Event() for sink in sinks}
        self._threads: dict[str, threading.Thread] = {}
        self.delivered = {sink.name: 0 for sink in sinks}
        self.last_success_monotonic = time.monotonic()

    def sinks_by_kind(self) -> dict[str, list[str]]:
        """Which destinations each kind of file is owed to."""
        mapping: dict[str, list[str]] = {"frame": [], "doc": []}
        for sink in self.sinks:
            for kind in mapping:
                if sink.accepts(kind):
                    mapping[kind].append(sink.name)
        return mapping

    def start(self) -> None:
        for sink in self.sinks:
            self._spawn(sink)

    def _spawn(self, sink: Sink) -> None:
        thread = threading.Thread(target=self._run, args=(sink,), name=f"deliver-{sink.name}", daemon=True)
        self._threads[sink.name] = thread
        thread.start()

    def ensure_alive(self) -> list[str]:
        """Restart workers that died unexpectedly. Returns their names."""
        restarted: list[str] = []
        if self._stop.is_set():
            return restarted
        for sink in self.sinks:
            thread = self._threads.get(sink.name)
            if thread is not None and not thread.is_alive():
                log.error("delivery worker for %s stopped unexpectedly, restarting", sink.name)
                self._spawn(sink)
                restarted.append(sink.name)
        return restarted

    def notify(self) -> None:
        for event in self._wake.values():
            event.set()

    def flush(self) -> None:
        """Send partial batches without waiting for them to fill up."""
        self._flush.set()
        self.notify()

    def stop(self) -> None:
        self._stop.set()
        self.notify()
        for thread in self._threads.values():
            thread.join(timeout=10.0)
        for sink in self.sinks:
            try:
                sink.close()
            except Exception:  # noqa: BLE001 - closing must not mask the shutdown
                log.exception("closing destination %s failed", sink.name)

    def blocked(self) -> dict[str, str]:
        """Destinations that are paused, with the reason."""
        stamp = now_ms()
        return {sink.name: sink.last_error for sink in self.sinks if sink.resume_at_ms > stamp + 5000}

    def _apply(self, sink: Sink, items: list[Artifact], results: dict[int, Result]) -> None:
        for item in items:
            result = results.get(item.id)
            if result is None:
                continue
            if result.ok:
                self._store.mark_done(item.id, sink.name)
                self.delivered[sink.name] += 1
                self.last_success_monotonic = time.monotonic()
            elif result.permanent:
                self._store.mark_failed(item.id, sink.name, result.error)
                log.error("%s: %s will not be delivered: %s", sink.name, item.rel_path, result.error)
            else:
                self._store.mark_retry(
                    item.id, sink.name, result.error, result.retry_after_s,
                    pending_state=json.dumps(result.state) if result.state else "",
                )
                log.warning("%s: %s failed, will retry: %s", sink.name, item.rel_path, result.error)

    def _run(self, sink: Sink) -> None:
        wake = self._wake[sink.name]
        while not self._stop.is_set():
            stamp = now_ms()
            if sink.resume_at_ms > stamp:
                wake.wait(min(1.0, (sink.resume_at_ms - stamp) / 1000.0))
                wake.clear()
                continue
            try:
                items = self._store.pending(sink.name, sink.batch_size, stamp)
            except Exception:  # noqa: BLE001 - keep the worker alive through database hiccups
                log.exception("%s: reading the queue failed", sink.name)
                self._stop.wait(2.0)
                continue
            if not items:
                wake.wait(1.0)
                wake.clear()
                continue
            oldest_age_s = (stamp - min(item.queued_ms for item in items)) / 1000.0
            flushed = self._flush.is_set()
            if (
                len(items) < sink.batch_size
                and oldest_age_s < sink.min_batch_age_s
                and not flushed
            ):
                wake.wait(0.5)
                wake.clear()
                continue
            if flushed:
                # The flush request is spent by the batch it let through; a
                # request made while this batch runs sets the flag again.
                self._flush.clear()
            try:
                results = sink.send(items)
                sink.last_error = ""
            except SinkUnavailable as error:
                sink.resume_at_ms = now_ms() + int(error.retry_after_s * 1000)
                sink.last_error = str(error)
                log.warning("%s unavailable for %.0f s: %s", sink.name, error.retry_after_s, error)
                continue
            except Exception as error:  # noqa: BLE001 - an unexpected fault is a retryable failure
                log.exception("%s: unexpected delivery error", sink.name)
                results = {item.id: Result(False, f"{type(error).__name__}: {error}") for item in items}
            try:
                self._apply(sink, items, results)
            except Exception:  # noqa: BLE001
                log.exception("%s: recording results failed", sink.name)
                self._stop.wait(2.0)
            if not results and sink.resume_at_ms <= now_ms():
                # Nothing was attempted and no pause was requested: avoid spinning.
                self._stop.wait(0.5)
