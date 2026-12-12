"""H.264 Annex B relay that makes a sparse live stream decodable in real time.

``screenrecord`` only emits a frame when the screen changes, and it writes a
raw Annex B byte stream without frame boundaries or timestamps. A decoder that
reads such a stream cannot know a frame is complete until the next one starts,
so the last frame before an idle period (the settled state we care about
most) would stay stuck inside the decoder.

The relay solves that without re-implementing a decoder. Every encoded buffer
arrives in one piece, so a short silence after data means the access unit is
complete. The relay then appends an access unit delimiter NAL, which tells
the parser the previous frame has ended. It also records the arrival time of
every picture so decoded frames get accurate capture timestamps.
"""

from __future__ import annotations

import os
import select
import threading
import time
from collections import deque
from typing import BinaryIO, Callable

ACCESS_UNIT_DELIMITER = b"\x00\x00\x00\x01\x09\xf0"

_START_CODE = b"\x00\x00\x01"
_NAL_SLICE = 1
_NAL_IDR = 5
_MAX_BACKLOG_BYTES = 64 * 1024 * 1024


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class PictureScanner:
    """Counts picture starts in an Annex B stream fed in arbitrary chunks.

    A picture starts at a slice NAL (type 1 or 5) whose ``first_mb_in_slice``
    is zero. That field is the first Exp-Golomb value of the slice header, so
    it is zero exactly when the first payload bit is set.
    """

    def __init__(self) -> None:
        self._tail = b""

    def feed(self, chunk: bytes) -> int:
        data = self._tail + chunk
        pictures = 0
        position = 0
        size = len(data)
        while True:
            index = data.find(_START_CODE, position)
            # The NAL header and the first payload byte must both be present.
            if index < 0 or index + 4 >= size:
                break
            nal_type = data[index + 3] & 0x1F
            if nal_type in (_NAL_SLICE, _NAL_IDR) and data[index + 4] & 0x80:
                pictures += 1
            position = index + 3
        # Keep the bytes that could still be the beginning of a start code
        # plus header, so a NAL split across chunks is seen exactly once.
        self._tail = data[max(position, size - 4) :]
        return pictures


class AnnexBRelay:
    """Copies an Annex B stream from ``source_fd`` to ``sink`` on two threads.

    The reader thread timestamps pictures the moment their bytes arrive, so
    the stamps stay correct even when the decoder falls behind. The writer
    thread forwards the bytes and injects the delimiter after ``flush_gap_ms``
    of silence.
    """

    def __init__(
        self,
        source_fd: int,
        sink: BinaryIO,
        flush_gap_ms: int,
        on_end: Callable[[], None] | None = None,
        name: str = "relay",
    ):
        self._source_fd = source_fd
        self._sink = sink
        self._flush_gap = flush_gap_ms / 1000.0
        self._on_end = on_end
        self._name = name
        self._chunks: deque[bytes] = deque()
        self._backlog = 0
        self._cond = threading.Condition()
        self._eof = False
        self._stop = threading.Event()
        self._scanner = PictureScanner()
        self.stamps: deque[int] = deque()
        self.pictures_in = 0
        self.frames_out = 0
        self.bytes_in = 0
        self.last_data_ms = 0
        self.error: str | None = None
        self._reader = threading.Thread(target=self._read_loop, name=f"{name}-read", daemon=True)
        self._writer = threading.Thread(target=self._write_loop, name=f"{name}-write", daemon=True)

    def start(self) -> None:
        self._reader.start()
        self._writer.start()

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()

    def join(self, timeout: float | None = None) -> None:
        self._reader.join(timeout)
        self._writer.join(timeout)

    @property
    def finished(self) -> bool:
        return not self._reader.is_alive() and not self._writer.is_alive()

    def in_flight(self) -> bool:
        """True while pictures were received that the decoder has not produced yet."""
        return self.frames_out < self.pictures_in

    def next_stamp(self) -> int:
        """Capture time for the next decoded frame."""
        with self._cond:
            self.frames_out += 1
            if self.stamps:
                return self.stamps.popleft()
        return now_ms()

    def _read_loop(self) -> None:
        try:
            while not self._stop.is_set():
                ready, _, _ = select.select([self._source_fd], [], [], 0.25)
                if not ready:
                    continue
                chunk = os.read(self._source_fd, 262144)
                if not chunk:
                    break
                arrival = now_ms()
                pictures = self._scanner.feed(chunk)
                with self._cond:
                    for _ in range(pictures):
                        self.stamps.append(arrival)
                    self.pictures_in += pictures
                    self.bytes_in += len(chunk)
                    self.last_data_ms = arrival
                    self._chunks.append(chunk)
                    self._backlog += len(chunk)
                    self._cond.notify_all()
                    # Bound memory if the decoder stalls completely.
                    while self._backlog > _MAX_BACKLOG_BYTES and not self._stop.is_set():
                        self._cond.wait(0.25)
        except (OSError, ValueError) as error:
            self.error = f"read failed: {error}"
        finally:
            with self._cond:
                self._eof = True
                self._cond.notify_all()

    def _write_loop(self) -> None:
        needs_flush = False
        flush_at = 0.0
        reconcile_at: float | None = None
        try:
            while not self._stop.is_set():
                with self._cond:
                    if not self._chunks and not self._eof:
                        if needs_flush:
                            self._cond.wait(max(0.0, flush_at - time.monotonic()))
                        else:
                            self._cond.wait(0.5)
                    chunk = self._chunks.popleft() if self._chunks else None
                    if chunk is not None:
                        self._backlog -= len(chunk)
                        self._cond.notify_all()
                    drained = self._eof and not self._chunks
                if chunk is not None:
                    self._sink.write(chunk)
                    self._sink.flush()
                    needs_flush = True
                    flush_at = time.monotonic() + self._flush_gap
                    reconcile_at = None
                    continue
                if needs_flush and (drained or time.monotonic() >= flush_at):
                    # Silence after data: the access unit is complete.
                    self._sink.write(ACCESS_UNIT_DELIMITER)
                    self._sink.flush()
                    needs_flush = False
                    reconcile_at = time.monotonic() + 1.0
                elif reconcile_at is not None and time.monotonic() >= reconcile_at:
                    self._reconcile()
                    reconcile_at = None
                if drained and not needs_flush:
                    break
        except (BrokenPipeError, OSError, ValueError) as error:
            self.error = self.error or f"write failed: {error}"
        finally:
            try:
                self._sink.close()
            except OSError:
                pass
            if self._on_end is not None:
                self._on_end()

    def _reconcile(self) -> None:
        """Drop stamps of pictures the decoder discarded.

        One second after a flush with no new data, every received picture has
        either been decoded or was rejected by the decoder. Leftover stamps
        would otherwise shift all later timestamps.
        """
        with self._cond:
            missing = self.pictures_in - self.frames_out
            if missing > 0 and not self._chunks:
                for _ in range(min(missing, len(self.stamps))):
                    self.stamps.popleft()
                self.frames_out = self.pictures_in
