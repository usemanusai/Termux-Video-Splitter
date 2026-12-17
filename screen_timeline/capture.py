"""Frame sources: live device capture and imported video files.

Both sources decode through an ffmpeg child process that writes YUV4MPEG2 to
a pipe. That format carries the frame size in its header and needs no colour
conversion, so reading a frame is a single copy and the change detector can
work on the brightness plane directly.
"""

from __future__ import annotations

import fcntl
import logging
import queue
import selectors
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import BinaryIO, Callable

import numpy as np

from .frames import Frame, i420_size
from .h264 import AnnexBRelay, now_ms

log = logging.getLogger("screen_timeline.capture")

_F_SETPIPE_SZ = 1031


NO_FRAME = object()


class CaptureError(RuntimeError):
    pass


# Reading the frame index of a huge file must not hang the import for ever.
PACKET_READ_TIMEOUT_S = 600.0


def _enlarge_pipe(stream: BinaryIO) -> None:
    """Ask the kernel for a 1 MiB pipe so full frames move in fewer wake-ups."""
    try:
        fcntl.fcntl(stream.fileno(), _F_SETPIPE_SZ, 1 << 20)
    except (OSError, ValueError):
        pass


def _drain_stderr(stream: BinaryIO, lines: deque[str]) -> None:
    try:
        for raw in iter(stream.readline, b""):
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                lines.append(text)
    except (OSError, ValueError):
        pass


def _terminate(process: subprocess.Popen, grace_s: float = 2.0) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        pass


class Y4MReader:
    """Minimal YUV4MPEG2 reader for 8-bit 4:2:0 streams."""

    def __init__(self, stream: BinaryIO):
        self._stream = stream
        self.width = 0
        self.height = 0
        self._frame_bytes = 0

    def _read_line(self, limit: int = 512) -> bytes | None:
        line = bytearray()
        while len(line) < limit:
            byte = self._stream.read(1)
            if not byte:
                return None
            if byte == b"\n":
                return bytes(line)
            line += byte
        raise CaptureError("YUV4MPEG2 header line is longer than expected")

    def read_header(self) -> bool:
        line = self._read_line()
        if line is None:
            return False
        tokens = line.split(b" ")
        if not tokens or tokens[0] != b"YUV4MPEG2":
            raise CaptureError(f"decoder did not produce YUV4MPEG2 (got {line[:40]!r})")
        colourspace = b"420"
        for token in tokens[1:]:
            if token[:1] == b"W":
                self.width = int(token[1:])
            elif token[:1] == b"H":
                self.height = int(token[1:])
            elif token[:1] == b"C":
                colourspace = token[1:]
        if self.width <= 0 or self.height <= 0:
            raise CaptureError("decoder header has no frame size")
        if not colourspace.startswith(b"420") or b"p1" in colourspace:
            raise CaptureError(f"unsupported pixel layout {colourspace!r}, expected 8-bit 4:2:0")
        self._frame_bytes = i420_size(self.width, self.height)
        return True

    def read_frame(self) -> np.ndarray | None:
        marker = self._read_line()
        if marker is None:
            return None
        if not marker.startswith(b"FRAME"):
            raise CaptureError(f"lost frame sync in decoder output (got {marker[:20]!r})")
        buffer = np.empty(self._frame_bytes, dtype=np.uint8)
        view = memoryview(buffer)
        filled = 0
        while filled < self._frame_bytes:
            count = self._stream.readinto(view[filled:])
            if not count:
                return None
            filled += count
        return buffer


class FrameQueue:
    """Hand-off between a reader thread and the processing loop.

    Live capture must never block the reader, so a full queue drops the
    oldest waiting frame: the newest frame is the one that matters, because
    it may be the settled state. Imported video blocks instead, so no frame
    is ever skipped.
    """

    def __init__(self, capacity: int, drop_oldest: bool):
        self._queue: queue.Queue[Frame | None] = queue.Queue(maxsize=capacity)
        self._drop_oldest = drop_oldest
        self.dropped = 0

    def put(self, frame: Frame | None, stop: threading.Event | None = None) -> None:
        while True:
            try:
                self._queue.put(frame, timeout=0.2)
                return
            except queue.Full:
                if self._drop_oldest:
                    try:
                        self._queue.get_nowait()
                        self.dropped += 1
                    except queue.Empty:
                        pass
                elif stop is not None and stop.is_set():
                    return

    def get(self, timeout: float) -> Frame | None | object:
        """Next frame, ``None`` at end of stream, or ``NO_FRAME`` when nothing arrived in time."""
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return NO_FRAME

    def empty(self) -> bool:
        return self._queue.empty()


LIVE_DECODER = [
    "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
    "-probesize", "32", "-analyzeduration", "0",
    "-flags", "low_delay", "-thread_type", "slice",
    "-f", "h264", "-i", "pipe:0",
    "-map", "0:v:0", "-fps_mode", "passthrough", "-pix_fmt", "yuv420p",
    "-flush_packets", "1", "-max_error_rate", "1",
    "-f", "yuv4mpegpipe", "pipe:1",
]


def file_decoder(path: str) -> list[str]:
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", f"file:{path}",
        "-map", "0:v:0", "-an", "-sn", "-dn",
        "-vf", "crop=trunc(iw/2)*2:trunc(ih/2)*2:0:0",
        "-fps_mode", "passthrough", "-pix_fmt", "yuv420p",
        "-max_error_rate", "1",
        "-f", "yuv4mpegpipe", "pipe:1",
    ]


class Segment:
    """One run of the capture command with its relay and decoder."""

    def __init__(self, index: int, argv: list[str], flush_gap_ms: int, emit: Callable[["Segment", Frame], None]):
        self.index = index
        self.argv = argv
        self.started_monotonic = time.monotonic()
        self.first_frame_ms: int | None = None
        self.frame_count = 0
        self.ended = threading.Event()
        self.error: str | None = None
        self.source_log: deque[str] = deque(maxlen=20)
        self.decoder_log: deque[str] = deque(maxlen=20)
        self.held: Frame | None = None
        self._emit = emit
        try:
            self._source = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
            )
        except OSError as error:
            raise CaptureError(f"cannot start capture command {argv[0]!r}: {error}") from error
        try:
            self._decoder = subprocess.Popen(
                LIVE_DECODER, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
            )
        except OSError as error:
            _terminate(self._source)
            raise CaptureError(f"cannot start ffmpeg: {error}") from error
        _enlarge_pipe(self._decoder.stdout)
        self.relay = AnnexBRelay(self._source.stdout.fileno(), self._decoder.stdin, flush_gap_ms, name=f"seg{index}")
        self._threads = [
            threading.Thread(target=_drain_stderr, args=(self._source.stderr, self.source_log), daemon=True),
            threading.Thread(target=_drain_stderr, args=(self._decoder.stderr, self.decoder_log), daemon=True),
            threading.Thread(target=self._read_frames, name=f"seg{index}-frames", daemon=True),
        ]
        self.relay.start()
        for thread in self._threads:
            thread.start()

    def _read_frames(self) -> None:
        reader = Y4MReader(self._decoder.stdout)
        try:
            if not reader.read_header():
                return
            while True:
                data = reader.read_frame()
                if data is None:
                    return
                stamp = self.relay.next_stamp()
                if self.first_frame_ms is None:
                    self.first_frame_ms = stamp
                self.frame_count += 1
                self._emit(self, Frame(stamp, reader.width, reader.height, data, self.index))
        except (CaptureError, OSError, ValueError) as error:
            self.error = str(error)
        finally:
            self.ended.set()

    @property
    def age_s(self) -> float:
        return time.monotonic() - self.started_monotonic

    def in_flight(self) -> bool:
        return not self.ended.is_set() and self.relay.in_flight()

    def describe_failure(self) -> str:
        """Best available explanation for why the segment ended."""
        if self.error:
            return self.error
        if self.relay.error:
            return self.relay.error
        code = self._source.poll()
        tail = "; ".join(list(self.source_log)[-2:] or list(self.decoder_log)[-2:])
        if code not in (None, 0):
            return f"capture command exited with status {code}" + (f": {tail}" if tail else "")
        return tail or "capture stream ended"

    def stop(self) -> None:
        self.relay.stop()
        _terminate(self._source)
        try:
            self._decoder.stdin.close()
        except OSError:
            pass
        _terminate(self._decoder)
        for stream in (self._source.stdout, self._source.stderr, self._decoder.stdout, self._decoder.stderr):
            try:
                stream.close()
            except OSError:
                pass
        self.ended.wait(timeout=3.0)

    def reap(self) -> None:
        """Release processes of a segment whose stream ended on its own."""
        _terminate(self._source, grace_s=1.0)
        _terminate(self._decoder, grace_s=1.0)
        for stream in (self._source.stdout, self._source.stderr, self._decoder.stdout, self._decoder.stderr):
            try:
                stream.close()
            except OSError:
                pass


@dataclass
class CaptureGap:
    """A period without a working capture stream."""

    start_ms: int
    end_ms: int
    reason: str


class LiveCapture:
    """Keeps a capture stream alive and reports gaps.

    ``argv_factory`` builds the command for one segment. When the device
    limits a recording to three minutes, the next segment is started shortly
    before the current one ends and both run in parallel for the overlap, so
    no screen change falls between two segments. Only one segment feeds the
    detector at a time: the newer one keeps its latest frame ready and takes
    over, starting with that frame, when the older one ends. Two encoders
    never render the same screen bit-identically, and mixing their frames
    would look like flicker.
    """

    def __init__(
        self,
        argv_factory: Callable[[], list[str]],
        frames: FrameQueue,
        flush_gap_ms: int,
        rotate_after_s: float | None,
        on_failure: Callable[[str], None] | None = None,
    ):
        self._argv_factory = argv_factory
        self._frames = frames
        self._flush_gap_ms = flush_gap_ms
        self._rotate_after_s = rotate_after_s
        self._on_failure = on_failure
        self._stop = threading.Event()
        self._segments: list[Segment] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._supervise, name="capture-supervisor", daemon=True)
        self.gaps: queue.Queue[CaptureGap] = queue.Queue()
        self.state = "starting"
        self.last_error = ""
        self.segments_started = 0
        self.restarts = 0
        self._decoded_done = 0
        self._gap_start_ms: int | None = None
        self._gap_reason = ""
        self._primary: int | None = None

    def _emit(self, segment: Segment, frame: Frame) -> None:
        with self._lock:
            if self._primary is None:
                self._primary = segment.index
            if segment.index != self._primary:
                segment.held = frame
                return
        self._frames.put(frame)

    def _promote(self, candidates: list[Segment]) -> None:
        """Hand the feed to the oldest running segment after the primary ended."""
        with self._lock:
            self._primary = candidates[0].index if candidates else None
            held = candidates[0].held if candidates else None
            if candidates:
                candidates[0].held = None
            if held is not None:
                # The held frame shows the screen as it is now. It is queued
                # under the same lock that publishes the new primary, so it
                # cannot lose a race against a frame the promoted segment
                # emits right away: the detector must never see time run
                # backwards across a segment handover.
                self._frames.put(Frame(now_ms(), held.width, held.height, held.data, held.segment))

    def update_rotation(self, rotate_after_s: float | None) -> None:
        """Adopt the rotation cadence of the capture path just found.

        A session that began on a user command has no rotation; if a
        reconnect resolves to a device whose screenrecord dies at a hard
        time limit, the overlap rotation has to start with that path, or
        every segment ends in a gap instead of an overlap.
        """
        self._rotate_after_s = rotate_after_s

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=15.0)
        with self._lock:
            segments = list(self._segments)
            self._segments.clear()
        for segment in segments:
            segment.stop()
        self.state = "stopped"

    def in_flight(self) -> bool:
        with self._lock:
            return any(segment.in_flight() for segment in self._segments)

    @property
    def frames_decoded(self) -> int:
        with self._lock:
            return self._decoded_done + sum(segment.frame_count for segment in self._segments)

    def _open_gap(self, reason: str) -> None:
        self.last_error = reason
        if self._gap_start_ms is None:
            self._gap_start_ms = now_ms()
            self._gap_reason = reason
            self.state = "reconnecting"
            log.warning("capture interrupted: %s", reason)

    def _close_gap(self, end_ms: int) -> None:
        if self._gap_start_ms is not None:
            self.gaps.put(CaptureGap(self._gap_start_ms, end_ms, self._gap_reason))
            log.info("capture resumed after %d ms", end_ms - self._gap_start_ms)
            self._gap_start_ms = None
            self._gap_reason = ""

    def _start_segment(self) -> Segment | None:
        if self._stop.is_set():
            return None
        try:
            segment = Segment(self.segments_started, self._argv_factory(), self._flush_gap_ms, self._emit)
        except CaptureError as error:
            self._open_gap(str(error))
            return None
        self.segments_started += 1
        with self._lock:
            self._segments.append(segment)
        return segment

    def _supervise(self) -> None:
        backoff = 1.0
        next_attempt = 0.0
        while not self._stop.is_set():
            with self._lock:
                segments = list(self._segments)
            live: list[Segment] = []
            failures: list[str] = []
            for segment in segments:
                if segment.ended.is_set():
                    planned = self._rotate_after_s is not None and segment.age_s >= self._rotate_after_s
                    # A planned end is the rotation working as designed, even
                    # when the screen was static for the segment's whole life:
                    # a stream that stays up produces no frames at all.
                    if not planned:
                        reason = segment.describe_failure()
                        failures.append(reason)
                        backoff = 1.0 if segment.age_s > 10.0 else min(30.0, backoff * 2)
                        next_attempt = time.monotonic() + backoff
                    segment.reap()
                    with self._lock:
                        if segment in self._segments:
                            self._segments.remove(segment)
                            self._decoded_done += segment.frame_count
                else:
                    live.append(segment)
            if failures and not live:
                # Every stream is gone, whether one or two ended inside this
                # pass: the gap is opened against the moment the last one
                # was seen alive, and a full device search replaces the
                # blind retry that a rotation overlap used to hide in.
                reason = failures[-1]
                self._open_gap(reason)
                self.restarts += 1
                if self._on_failure is not None:
                    self._on_failure(reason)
            with self._lock:
                primary_gone = self._primary is not None and all(s.index != self._primary for s in live)
            if primary_gone:
                self._promote(live)

            if live:
                newest = live[-1]
                # A stream that stays up counts as working even before its
                # first frame: a static screen produces no frames at all.
                if newest.first_frame_ms is not None:
                    self._close_gap(newest.first_frame_ms)
                    self.state = "running"
                elif newest.age_s > 2.0:
                    self._close_gap(now_ms())
                    self.state = "running"
                rotate = (
                    self._rotate_after_s is not None
                    and len(live) == 1
                    and newest.age_s >= self._rotate_after_s
                )
                if rotate and not self._stop.is_set():
                    self._start_segment()
            elif time.monotonic() >= next_attempt:
                if self._start_segment() is None:
                    backoff = min(30.0, backoff * 2)
                    next_attempt = time.monotonic() + backoff
            self._stop.wait(0.2)


@dataclass
class VideoInfo:
    width: int
    height: int
    duration_ms: int
    frame_count: int


def probe_video(path: str) -> tuple[VideoInfo, list[int]]:
    """Read presentation timestamps of every video frame without decoding.

    Returns stream facts and the sorted timestamps in milliseconds, starting
    at zero. Reading packet timing is fast for MP4 and MOV, and limited by
    disk speed for containers without an index.
    """
    try:
        stream = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,avg_frame_rate:format=duration",
                "-of", "default=noprint_wrappers=1", f"file:{path}",
            ],
            capture_output=True, text=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CaptureError(f"ffprobe failed: {error}") from error
    if stream.returncode != 0:
        raise CaptureError(f"cannot read video: {stream.stderr.strip() or 'ffprobe error'}")
    facts: dict[str, str] = {}
    for line in stream.stdout.splitlines():
        key, _, value = line.partition("=")
        facts[key.strip()] = value.strip()
    if "width" not in facts or "height" not in facts:
        raise CaptureError("the file has no video stream")

    rate = 30.0
    numerator, _, denominator = facts.get("avg_frame_rate", "").partition("/")
    try:
        if float(denominator or 1) > 0 and float(numerator) > 0:
            rate = float(numerator) / float(denominator or 1)
    except ValueError:
        pass

    try:
        packets = subprocess.Popen(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "packet=pts_time,dts_time,flags",
                "-of", "csv=p=0", f"file:{path}",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
    except OSError as error:
        raise CaptureError(f"ffprobe failed: {error}") from error
    stamps: list[float | None] = []
    assert packets.stdout is not None
    deadline = time.monotonic() + PACKET_READ_TIMEOUT_S
    reader: selectors.BaseSelector | None = selectors.DefaultSelector()
    try:
        reader.register(packets.stdout, selectors.EVENT_READ)
    except (ValueError, OSError):
        # No file descriptor behind the stream: the wait cannot watch it,
        # so the deadline degrades to a per-line check.
        reader.close()
        reader = None
    try:
        while True:
            # The wait itself carries the deadline: an ffprobe that stalls
            # without producing a line (a huge file on a wedged mount) must
            # hit the timeout, not block a read for ever.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CaptureError(
                    f"reading the frame index took longer than {PACKET_READ_TIMEOUT_S:.0f} s"
                )
            if reader is not None and not reader.select(remaining):
                raise CaptureError(
                    f"reading the frame index took longer than {PACKET_READ_TIMEOUT_S:.0f} s"
                )
            line = packets.stdout.readline()
            if not line:
                break
            parts = line.strip().split(",")
            if len(parts) < 3:
                continue
            if "D" in parts[2]:
                continue
            value = parts[0] if parts[0] not in ("", "N/A") else parts[1]
            try:
                stamps.append(float(value))
            except ValueError:
                # The timestamp exists but is not readable; the frame is kept
                # and its position is filled in below.
                stamps.append(None)
    finally:
        if reader is not None:
            reader.close()
        # A hung ffprobe (a huge file on a slow network mount) must not hang
        # the import for ever.
        _terminate(packets, grace_s=2.0)
    if not any(stamp is not None for stamp in stamps):
        raise CaptureError("the video stream has no readable frames")
    known = sorted(stamp for stamp in stamps if stamp is not None)
    origin = known[0]
    # Everything here works in seconds: ffprobe reports presentation
    # timestamps in seconds, and the fallbacks below interpolate in the same
    # unit. The conversion to milliseconds happens once, at the end.
    step_s = 1.0 / rate
    step_ms = 1000.0 / rate
    # Frames with an unreadable timestamp are interpolated between their
    # neighbours in stream order, so the timeline keeps its shape instead of
    # pushing them all to the end. The filled list is sorted afterwards,
    # because packets arrive in decode order while the timeline is
    # presentation order.
    resolved: list[float] = []
    previous: float | None = None
    pending = 0
    for stamp in stamps:
        if stamp is None:
            pending += 1
            continue
        if pending and previous is not None:
            gap = (stamp - previous) / (pending + 1)
            resolved.extend(previous + gap * index for index in range(1, pending + 1))
        elif pending:
            resolved.extend(stamp - step_s * index for index in range(pending, 0, -1))
        pending = 0
        previous = stamp
        resolved.append(stamp)
    if pending:
        resolved.extend(known[-1] + step_s * index for index in range(1, pending + 1))
    resolved.sort()
    timeline = [int(round((stamp - origin) * 1000)) for stamp in resolved]
    duration_ms = timeline[-1] + int(round(step_ms))
    info = VideoInfo(int(facts["width"]), int(facts["height"]), duration_ms, len(timeline))
    return info, timeline


class FileCapture:
    """Decodes a video file into frames stamped with their presentation time."""

    def __init__(self, path: str, frames: FrameQueue):
        self.path = path
        self._frames = frames
        self.info, self._timeline = probe_video(path)
        self._stop = threading.Event()
        self.error: str | None = None
        # Set when the decoder exited with a failure after frames were
        # already produced: the import keeps what it has and marks the
        # session as ending early instead of failing as a whole.
        self.truncated = False
        self.frames_decoded = 0
        self._decoder_log: deque[str] = deque(maxlen=20)
        self._decoder: subprocess.Popen | None = None
        self._thread = threading.Thread(target=self._run, name="file-capture", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._decoder is not None:
            _terminate(self._decoder)
        self._thread.join(timeout=5.0)

    def _timestamp(self, index: int) -> int:
        if index < len(self._timeline):
            return self._timeline[index]
        # More frames than packets: continue at the average frame spacing.
        if len(self._timeline) > 1:
            step = (self._timeline[-1] - self._timeline[0]) / (len(self._timeline) - 1)
        else:
            step = 33.0
        return int(round(self._timeline[-1] + step * (index - len(self._timeline) + 1)))

    def _run(self) -> None:
        try:
            self._decoder = subprocess.Popen(
                file_decoder(self.path),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            )
        except OSError as error:
            self.error = f"cannot start ffmpeg: {error}"
            self._frames.put(None, self._stop)
            return
        _enlarge_pipe(self._decoder.stdout)
        drain = threading.Thread(target=_drain_stderr, args=(self._decoder.stderr, self._decoder_log), daemon=True)
        drain.start()
        reader = Y4MReader(self._decoder.stdout)
        try:
            if reader.read_header():
                while not self._stop.is_set():
                    data = reader.read_frame()
                    if data is None:
                        break
                    frame = Frame(self._timestamp(self.frames_decoded), reader.width, reader.height, data)
                    self.frames_decoded += 1
                    self._frames.put(frame, self._stop)
        except (CaptureError, OSError, ValueError) as error:
            self.error = str(error)
        finally:
            code = self._decoder.wait()
            if self.frames_decoded == 0 and self.error is None:
                tail = "; ".join(self._decoder_log) or f"ffmpeg exited with status {code}"
                self.error = f"no frames decoded: {tail}"
            elif code not in (0, None) and self.error is None:
                # The decoder stopped before the file did. The frames so far
                # are kept, but the bundle must not present the result as a
                # complete recording of the source.
                self.truncated = True
                log.warning("decoder stopped before the end of %s (exit status %s)", self.path, code)
            self._frames.put(None, self._stop)
