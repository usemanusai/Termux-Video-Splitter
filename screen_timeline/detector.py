"""Change detection and human-noise classification.

Two cooperating parts, both free of I/O so they can be tested deterministically:

``ChangeDetector`` turns a stream of frames into store requests. It keeps one
frame per settled screen state, samples long continuous motion at a fixed
interval, and reports motion spans. Idle time produces nothing at all.

``StateTracker`` looks at the stored states and recognises when the screen
returns to an earlier state. A short excursion that ends where it started
(a notification banner, a mis-tap that is backed out at once) is a transient
and can be removed before it is delivered. A return after a longer excursion
is a revisit and is recorded by reference instead of storing the image again.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Union

import cv2
import numpy as np

from .config import DetectionConfig
from .frames import Frame

TRIGGER_INITIAL = "initial"
TRIGGER_SETTLED = "settled"
TRIGGER_BURST = "burst"
TRIGGER_RESIZED = "resized"
TRIGGER_FINAL = "final"

STATE_TRIGGERS = (TRIGGER_INITIAL, TRIGGER_SETTLED, TRIGGER_RESIZED, TRIGGER_FINAL)

Box = tuple[float, float, float, float]


class Analyzer:
    """Reduces frames to small masked luma images and compares them.

    Frames are subsampled by plain striding, which costs almost nothing and
    is enough for change detection. Ignored regions (status bar, navigation
    bar, custom rectangles) are zeroed in the small image, so they can never
    differ between two frames.
    """

    def __init__(self, width: int, height: int, config: DetectionConfig):
        self.width = width
        self.height = height
        self.step = max(1, int(round(width / config.analysis_width)))
        self.small_h = len(range(0, height, self.step))
        self.small_w = len(range(0, width, self.step))
        self.pixel_threshold = int(config.pixel_threshold)
        mask = np.ones((self.small_h, self.small_w), dtype=bool)
        top_rows = int(round(config.ignore_top * self.small_h))
        bottom_rows = int(round(config.ignore_bottom * self.small_h))
        if top_rows:
            mask[:top_rows, :] = False
        if bottom_rows:
            mask[self.small_h - bottom_rows :, :] = False
        for x0, y0, x1, y1 in config.ignore_regions:
            mask[
                int(y0 * self.small_h) : int(np.ceil(y1 * self.small_h)),
                int(x0 * self.small_w) : int(np.ceil(x1 * self.small_w)),
            ] = False
        if not mask.any():
            # With nothing left to compare, every difference divides by one
            # pixel and encoder noise reads as a change across the whole
            # screen. This is a broken configuration, not a small canvas.
            raise ValueError(
                "the ignored regions cover the whole analysed screen; leave something to analyse"
            )
        self._ignored = ~mask
        self._has_ignored = bool(self._ignored.any())
        self.valid_pixels = max(1, int(mask.sum()))

    def matches(self, frame: Frame) -> bool:
        return frame.width == self.width and frame.height == self.height

    def small(self, frame: Frame) -> np.ndarray:
        image = np.array(frame.luma[:: self.step, :: self.step], copy=True)
        if self._has_ignored:
            image[self._ignored] = 0
        return image

    def _binary(self, a: np.ndarray, b: np.ndarray) -> np.ndarray:
        difference = cv2.absdiff(a, b)
        _, binary = cv2.threshold(difference, self.pixel_threshold, 255, cv2.THRESH_BINARY)
        return binary

    def fraction(self, a: np.ndarray, b: np.ndarray) -> float:
        """Share of analysed pixels that differ by more than the pixel threshold."""
        return cv2.countNonZero(self._binary(a, b)) / self.valid_pixels

    def fraction_and_box(self, a: np.ndarray, b: np.ndarray) -> tuple[float, Box | None]:
        """Changed share plus the region that holds the change, normalised to 0..1.

        The region spans the 1st to the 99th percentile of changed pixels in
        each direction. A plain bounding box would be stretched across the
        screen by a handful of stray pixels that video compression flips far
        away from the real change.
        """
        binary = self._binary(a, b)
        count = cv2.countNonZero(binary)
        if count == 0:
            return 0.0, None
        y0, y1 = self._percentile_span(np.count_nonzero(binary, axis=1), count)
        x0, x1 = self._percentile_span(np.count_nonzero(binary, axis=0), count)
        box = (
            round(x0 / self.small_w, 4),
            round(y0 / self.small_h, 4),
            round((x1 + 1) / self.small_w, 4),
            round((y1 + 1) / self.small_h, 4),
        )
        return count / self.valid_pixels, box

    @staticmethod
    def _percentile_span(counts: np.ndarray, total: int) -> tuple[int, int]:
        cumulative = np.cumsum(counts)
        low = int(np.searchsorted(cumulative, total * 0.01, side="right"))
        high = int(np.searchsorted(cumulative, total * 0.99, side="left"))
        last = len(counts) - 1
        return min(low, last), min(max(high, low), last)


@dataclass
class StoreRequest:
    """The detector wants this frame kept."""

    frame: Frame
    small: np.ndarray
    trigger: str
    change: float
    box: Box | None


@dataclass
class MotionStart:
    ts_ms: int


@dataclass
class MotionSpan:
    """A finished period of continuous screen change."""

    start_ms: int
    end_ms: int
    peak_change: float
    stored: int


@dataclass
class PromoteLast:
    """The most recent sample turned out to be the settled state."""

    ts_ms: int


DetectorOutput = Union[StoreRequest, MotionStart, MotionSpan, PromoteLast]


class ChangeDetector:
    """Decides which frames are worth keeping.

    The detector is driven by ``on_frame`` for every decoded frame and by
    ``tick`` with the current time. Live capture delivers frames only while
    the screen changes, so ``tick`` is what notices that motion has stopped.
    Imported video delivers frames continuously and uses frame timestamps as
    the clock, which makes both sources behave identically.
    """

    def __init__(self, config: DetectionConfig):
        self.config = config
        self.analyzer: Analyzer | None = None
        self.burst_enabled = True
        self.frames_seen = 0
        self._alt_small: np.ndarray | None = None
        self._ref_small: np.ndarray | None = None
        self._written_small: np.ndarray | None = None
        self._latest: Frame | None = None
        self._latest_small: np.ndarray | None = None
        self._in_motion = False
        self._motion_start = 0
        self._last_motion = 0
        self._last_store = 0
        self._peak = 0.0
        self._stored_in_span = 0
        self._last_trigger = ""

    @property
    def in_motion(self) -> bool:
        return self._in_motion

    def note_written(self, request: StoreRequest) -> None:
        """Record that a requested frame really reached the disk.

        Change detection compares against the last frame the session asked to
        store, which may later be dropped when storage is full. Recovery
        compares against the last frame that was actually kept instead.
        """
        self._written_small = request.small

    def note_dropped(self, small: np.ndarray | None) -> None:
        """A stored frame was erased, so it no longer represents the disk.

        Transients (a notification banner, a mis-tap that is backed out) drop
        frames that were written a moment ago. The state that remains on disk
        is the one the screen returned to, and recovery has to compare
        against that instead.
        """
        self._written_small = small

    def _store(self, frame: Frame, small: np.ndarray, trigger: str, change: float, box: Box | None) -> StoreRequest:
        self._ref_small = small
        self._last_store = frame.ts_ms
        self._last_trigger = trigger
        if self._in_motion:
            self._stored_in_span += 1
        return StoreRequest(frame=frame, small=small, trigger=trigger, change=round(change, 6), box=box)

    def on_frame(self, frame: Frame) -> list[DetectorOutput]:
        outputs: list[DetectorOutput] = []
        self.frames_seen += 1

        if self.analyzer is None or not self.analyzer.matches(frame):
            # First frame, or the stream changed resolution. Either way there
            # is nothing comparable, so the frame starts a fresh baseline.
            trigger = TRIGGER_INITIAL if self.analyzer is None else TRIGGER_RESIZED
            if self._in_motion:
                outputs.append(self._end_motion())
            self.analyzer = Analyzer(frame.width, frame.height, self.config)
            small = self.analyzer.small(frame)
            self._alt_small = None
            self._latest = frame
            self._latest_small = small
            outputs.append(self._store(frame, small, trigger, 1.0, (0.0, 0.0, 1.0, 1.0)))
            return outputs

        analyzer = self.analyzer
        small = analyzer.small(frame)
        change_prev = analyzer.fraction(self._latest_small, small)
        if change_prev < self.config.min_change_settled / 8:
            # Nothing new on screen. The earlier frame stays the current one,
            # so a settled state keeps the time it first appeared, and
            # encoder noise never adds up to a change.
            return outputs
        change_ref, box = analyzer.fraction_and_box(self._ref_small, small)

        # A small element that flips between two looks (text cursor, blinking
        # indicator) returns to the look it had before its last change. That
        # is not progress, so it must not keep a motion span alive.
        distinct = change_prev >= self.config.min_change_settled
        oscillating = False
        if distinct and self._alt_small is not None and change_prev < self.config.min_change_burst:
            oscillating = analyzer.fraction(self._alt_small, small) < self.config.min_change_settled
        if distinct:
            self._alt_small = self._latest_small
        self._latest = frame
        self._latest_small = small

        # A frame counts as motion when it visibly differs from its
        # predecessor. It also counts when it moved only a little but many
        # such steps have added up to a real difference from the last stored
        # frame, which is how a slow progress bar behaves.
        creeping = not distinct and change_ref >= self.config.min_change_burst
        significant = (distinct and not oscillating) or creeping
        if significant:
            if not self._in_motion:
                self._in_motion = True
                self._motion_start = frame.ts_ms
                self._peak = 0.0
                self._stored_in_span = 0
                outputs.append(MotionStart(ts_ms=frame.ts_ms))
            self._last_motion = frame.ts_ms
        if self._in_motion:
            self._peak = max(self._peak, change_ref)
            sampled_since = max(self._last_store, self._motion_start)
            if (
                self.burst_enabled
                and change_ref >= self.config.min_change_burst
                and frame.ts_ms - sampled_since >= self.config.burst_interval_ms
            ):
                outputs.append(self._store(frame, small, TRIGGER_BURST, change_ref, box))
        return outputs

    def _end_motion(self) -> MotionSpan:
        self._in_motion = False
        return MotionSpan(
            start_ms=self._motion_start,
            end_ms=self._last_motion,
            peak_change=round(self._peak, 6),
            stored=self._stored_in_span,
        )

    def _settle(self, trigger: str) -> list[DetectorOutput]:
        outputs: list[DetectorOutput] = []
        assert self.analyzer is not None and self._latest is not None
        change_ref, box = self.analyzer.fraction_and_box(self._ref_small, self._latest_small)
        if change_ref >= self.config.min_change_settled:
            outputs.append(self._store(self._latest, self._latest_small, trigger, change_ref, box))
        elif self._last_trigger == TRIGGER_BURST and self._stored_in_span > 0:
            # The last sample of this span already shows the settled screen.
            self._last_trigger = trigger
            outputs.append(PromoteLast(ts_ms=self._latest.ts_ms))
        outputs.append(self._end_motion())
        return outputs

    def tick(self, now_ms: int) -> list[DetectorOutput]:
        """Close the current motion span once the screen has been still long enough."""
        if self._in_motion and now_ms - self._last_motion >= self.config.settle_ms:
            return self._settle(TRIGGER_SETTLED)
        return []

    def snapshot(self) -> StoreRequest | None:
        """Request the current screen if it differs from the last kept frame.

        Used when storing resumes after a storage pause, so the state that is
        on screen right now is not lost until the next change.
        """
        if self.analyzer is None or self._latest is None:
            return None
        written = self._written_small
        if written is None or written.shape != self._latest_small.shape:
            # Nothing survived the pause, so whatever is on screen is new.
            return self._store(self._latest, self._latest_small, TRIGGER_SETTLED, 1.0, (0.0, 0.0, 1.0, 1.0))
        change_ref, box = self.analyzer.fraction_and_box(written, self._latest_small)
        if change_ref < self.config.min_change_settled:
            return None
        return self._store(self._latest, self._latest_small, TRIGGER_SETTLED, change_ref, box)

    def flush(self) -> list[DetectorOutput]:
        """End of capture: keep the last state even if it had not settled yet."""
        if self._in_motion:
            return self._settle(TRIGGER_FINAL)
        return []


@dataclass
class _StoredFrame:
    frame_id: str
    ts_ms: int
    trigger: str
    small: np.ndarray
    released: bool = False
    dropped: bool = False


@dataclass
class _Anchor:
    """A settled screen state the session may return to."""

    frame_id: str
    ts_ms: int
    small: np.ndarray
    left_ms: int | None = None


@dataclass
class NewState:
    pass


@dataclass
class Revisit:
    """The screen is back at an earlier state after a real excursion."""

    same_as: str
    away_ms: int


@dataclass
class Transient:
    """A short excursion that ended where it started."""

    kind: str
    same_as: str
    start_ms: int
    end_ms: int
    box: Box | None
    drop_ids: list[str] = field(default_factory=list)
    kept_ids: list[str] = field(default_factory=list)


Verdict = Union[NewState, Revisit, Transient]

TRANSIENT_BRIEF = "brief_detour"
TRANSIENT_BANNER = "banner"

_MAX_ANCHORS = 8


class StateTracker:
    """Recognises returns to earlier screen states and manages the delivery hold."""

    def __init__(self, config: DetectionConfig, hold_ms: int):
        self.config = config
        self.hold_ms = hold_ms
        self._anchors: deque[_Anchor] = deque(maxlen=_MAX_ANCHORS)
        self._recent: deque[_StoredFrame] = deque()
        longest = max(config.brief_detour_max_ms, config.banner_max_ms)
        self._horizon_ms = max(hold_ms, longest + config.settle_ms + 1000)
        self._tentative_departure = False

    def reset(self) -> None:
        """Forget known states, for example after a resolution change."""
        self._anchors.clear()

    def note_motion_start(self, ts_ms: int) -> None:
        """Remember when the screen left the current state."""
        if self._anchors and self._anchors[-1].left_ms is None:
            self._anchors[-1].left_ms = ts_ms
            self._tentative_departure = True

    def note_motion_without_change(self) -> None:
        """A motion span ended on the screen it started from: nothing was left."""
        if self._tentative_departure and self._anchors:
            self._anchors[-1].left_ms = None
        self._tentative_departure = False

    def classify(self, request: StoreRequest, analyzer: Analyzer) -> Verdict:
        """Compare a newly settled frame with earlier states."""
        if request.trigger not in (TRIGGER_SETTLED, TRIGGER_FINAL):
            return NewState()
        ts = request.frame.ts_ms
        match: _Anchor | None = None
        for anchor in reversed(self._anchors):
            if ts - anchor.ts_ms > self.config.revert_window_ms:
                break
            if anchor.small.shape != request.small.shape:
                continue
            if analyzer.fraction(anchor.small, request.small) < self.config.min_change_settled:
                match = anchor
                break
        if match is None:
            return NewState()

        left_ms = match.left_ms if match.left_ms is not None else ts
        away_ms = max(0, ts - left_ms)
        run = [f for f in self._recent if f.ts_ms > match.ts_ms and not f.dropped]
        all_recent = all(f.ts_ms >= left_ms for f in run)

        kind: str | None = None
        box: Box | None = None
        if all_recent and away_ms <= self.config.brief_detour_max_ms:
            kind = TRANSIENT_BRIEF
        elif all_recent and run and away_ms <= self.config.banner_max_ms:
            lowest = 0.0
            x_min, y_min, x_max = 1.0, 1.0, 0.0
            for stored in run:
                _, stored_box = analyzer.fraction_and_box(match.small, stored.small)
                if stored_box is None:
                    continue
                lowest = max(lowest, stored_box[3])
                x_min, y_min, x_max = min(x_min, stored_box[0]), min(y_min, stored_box[1]), max(x_max, stored_box[2])
            if 0.0 < lowest <= self.config.banner_zone:
                kind = TRANSIENT_BANNER
                box = (x_min, y_min, x_max, lowest)

        if kind is None:
            # A genuine return. Keep everything, and record a fresh anchor so
            # a later excursion is measured from now.
            self._anchors.append(_Anchor(frame_id=match.frame_id, ts_ms=ts, small=match.small))
            return Revisit(same_as=match.frame_id, away_ms=away_ms)

        drop_ids: list[str] = []
        kept_ids: list[str] = []
        for stored in run:
            if stored.released:
                kept_ids.append(stored.frame_id)
            else:
                stored.dropped = True
                drop_ids.append(stored.frame_id)
        # The excursion is erased: forget the states it visited and treat the
        # matched state as current again.
        while self._anchors and self._anchors[-1] is not match:
            self._anchors.pop()
        match.left_ms = None
        return Transient(
            kind=kind,
            same_as=match.frame_id,
            start_ms=left_ms,
            end_ms=ts,
            box=box,
            drop_ids=drop_ids,
            kept_ids=kept_ids,
        )

    def register(self, request: StoreRequest, frame_id: str) -> None:
        """Record a frame that was written to disk."""
        stored = _StoredFrame(
            frame_id=frame_id,
            ts_ms=request.frame.ts_ms,
            trigger=request.trigger,
            small=request.small,
            released=self.hold_ms == 0,
        )
        self._recent.append(stored)
        self._tentative_departure = False
        if request.trigger in STATE_TRIGGERS:
            self._anchors.append(_Anchor(frame_id=frame_id, ts_ms=request.frame.ts_ms, small=request.small))

    def anchor_small(self, frame_id: str) -> np.ndarray | None:
        """The comparison image of a stored state the screen returned to."""
        for anchor in reversed(self._anchors):
            if anchor.frame_id == frame_id:
                return anchor.small
        return None

    def promote(self, frame_id: str) -> bool:
        """Treat a stored sample as a settled state the session may return to."""
        for stored in reversed(self._recent):
            if stored.frame_id == frame_id:
                if stored.dropped:
                    return False
                stored.trigger = TRIGGER_SETTLED
                self._anchors.append(_Anchor(frame_id=frame_id, ts_ms=stored.ts_ms, small=stored.small))
                return True
        return False

    def release_due(self, now_ms: int) -> list[str]:
        """Frame ids whose hold has expired and that may now be delivered."""
        released: list[str] = []
        for stored in self._recent:
            if not stored.released and not stored.dropped and now_ms - stored.ts_ms >= self.hold_ms:
                stored.released = True
                released.append(stored.frame_id)
        while self._recent and now_ms - self._recent[0].ts_ms > self._horizon_ms:
            head = self._recent[0]
            if not head.released and not head.dropped:
                break
            self._recent.popleft()
        return released

    def release_all(self) -> list[str]:
        """End of session: everything still held is final."""
        released = [f.frame_id for f in self._recent if not f.released and not f.dropped]
        for stored in self._recent:
            stored.released = True
        return released
