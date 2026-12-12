from __future__ import annotations

import screens as S
from conftest import make_frame, small

from screen_timeline.config import DetectionConfig
from screen_timeline.detector import (
    ChangeDetector,
    MotionSpan,
    NewState,
    PromoteLast,
    Revisit,
    StateTracker,
    StoreRequest,
    Transient,
)

LINES = ["User: run the test suite", "Agent: thinking...", "Agent: reading files in src/"]


class Harness:
    """Feeds frames at 30 fps like an imported recording and applies tracker verdicts."""

    def __init__(self, **overrides):
        self.config = DetectionConfig(**overrides)
        self.detector = ChangeDetector(self.config)
        longest = max(self.config.brief_detour_max_ms, self.config.banner_max_ms)
        self.tracker = StateTracker(self.config, longest + self.config.settle_ms + 500)
        self.stored: list[tuple[str, int, str]] = []
        self.dropped: list[str] = []
        self.events: list[object] = []
        self.spans: list[MotionSpan] = []
        self.now = 0
        self._last_id = None
        self._count = 0

    def _handle(self, outputs):
        for output in outputs:
            if isinstance(output, StoreRequest):
                verdict = self.tracker.classify(output, self.detector.analyzer)
                if isinstance(verdict, NewState):
                    self._count += 1
                    frame_id = f"f{self._count}"
                    self._last_id = frame_id
                    self.tracker.register(output, frame_id)
                    self.stored.append((frame_id, output.frame.ts_ms, output.trigger))
                else:
                    self.events.append(verdict)
                    if isinstance(verdict, Transient):
                        self.dropped.extend(verdict.drop_ids)
            elif isinstance(output, MotionSpan):
                self.spans.append(output)
                if output.stored == 0:
                    self.tracker.note_motion_without_change()
            elif isinstance(output, PromoteLast):
                self.tracker.promote(self._last_id)
                self.events.append(output)
            else:
                self.tracker.note_motion_start(output.ts_ms)

    def show(self, image, duration_ms: int, step_ms: int = 33):
        """Keep one image on screen for a while."""
        end = self.now + duration_ms
        while self.now < end:
            self._handle(self.detector.tick(self.now))
            self._handle(self.detector.on_frame(make_frame(image, self.now)))
            self.now += step_ms

    def finish(self):
        self._handle(self.detector.tick(self.now + 10_000))
        self._handle(self.detector.flush())

    def kept(self):
        return [entry for entry in self.stored if entry[0] not in self.dropped]


def test_idle_screen_stores_only_the_first_frame():
    h = Harness()
    h.show(small(S.chat(LINES)), 20_000)
    h.finish()
    assert [(t, trig) for _, t, trig in h.stored] == [(0, "initial")]
    assert h.spans == []


def test_change_is_stored_once_with_the_time_it_appeared():
    h = Harness()
    h.show(small(S.chat(LINES)), 2000)
    appeared = h.now
    h.show(small(S.chat(LINES + ["Agent: running pytest -q"])), 3000)
    h.finish()
    assert [(t, trig) for _, t, trig in h.stored] == [(0, "initial"), (appeared, "settled")]


def test_status_bar_changes_are_ignored():
    h = Harness()
    h.show(small(S.chat(LINES)), 1000)
    h.show(small(S.chat(LINES, clock="12:42", battery="86%")), 2000)
    h.show(small(S.chat(LINES, clock="12:43", battery="15%")), 2000)
    h.finish()
    assert len(h.stored) == 1


def test_blinking_cursor_does_not_create_frames():
    h = Harness()
    base = S.chat(LINES)
    h.show(small(base), 1000)
    for index in range(20):
        h.show(small(S.cursor(base, 900, 600) if index % 2 == 0 else base), 500)
    h.finish()
    assert len(h.stored) == 1


def test_larger_blinking_element_is_treated_as_oscillation():
    h = Harness()
    base = S.chat(LINES)
    blink = S.touch_dot(base, 500, 1500)
    h.show(small(base), 1000)
    for index in range(20):
        h.show(small(blink if index % 2 == 0 else base), 300)
    h.finish()
    # At most the first appearance is kept. It must not produce a frame per blink.
    assert len(h.stored) <= 2
    assert len([s for s in h.spans if s.stored == 0]) <= 3


def test_spinner_is_activity_without_frames():
    h = Harness()
    base = S.chat(LINES)
    h.show(small(base), 1000)
    started = h.now
    for index in range(60):
        h.show(small(S.spinner(base, (index * 36) % 360, r=60)), 100)
    h.show(small(base), 2000)
    h.finish()
    assert len(h.stored) == 1
    long_spans = [s for s in h.spans if s.end_ms - s.start_ms >= 5000]
    assert len(long_spans) == 1 and long_spans[0].stored == 0
    assert abs(long_spans[0].start_ms - started) <= 40


def test_continuous_change_is_sampled_then_settles():
    h = Harness()
    lines = list(LINES)
    h.show(small(S.chat(lines)), 1000)
    for index in range(20):
        lines = lines + [f"Agent: step {index}"]
        h.show(small(S.chat(lines)), 250)
    h.show(small(S.chat(lines)), 3000)
    h.finish()
    triggers = [trig for _, _, trig in h.stored]
    assert triggers[0] == "initial"
    assert triggers.count("burst") in (4, 5)
    # The final wording is a state: either stored as settled or promoted from the last sample.
    assert triggers[-1] == "settled" or any(isinstance(e, PromoteLast) for e in h.events)
    burst_times = [t for _, t, trig in h.stored if trig == "burst"]
    gaps = [b - a for a, b in zip(burst_times, burst_times[1:], strict=False)]
    assert all(950 <= gap <= 1300 for gap in gaps)


def test_sample_that_is_already_final_is_promoted_to_state():
    h = Harness()
    base = S.chat(LINES)
    final = S.chat(LINES + ["Agent: running pytest -q", "Agent: 42 passed in 3.1 s"])
    h.show(small(base), 1000)
    for index in range(30):
        h.show(small(S.spinner(base, (index * 36) % 360, r=60)), 100)
    h.show(small(final), 3000)
    h.show(small(S.banner(final)), 3000)
    h.show(small(final), 3000)
    h.finish()
    assert any(isinstance(e, PromoteLast) for e in h.events)
    # Because the promoted frame is a known state, the banner over it is recognised.
    assert [e.kind for e in h.events if isinstance(e, Transient)] == ["banner"]


def test_slow_creep_is_eventually_stored():
    h = Harness()
    import cv2

    base = S.chat(LINES)
    h.show(small(base), 1000)
    for width in range(0, 1000, 4):
        image = base.copy()
        cv2.rectangle(image, (40, 1500), (40 + width, 1530), (60, 90, 200), -1)
        h.show(small(image), 100)
    h.finish()
    assert len(h.stored) >= 3


def test_notification_banner_is_removed_as_transient():
    h = Harness()
    base = S.chat(LINES)
    h.show(small(base), 2000)
    h.show(small(S.banner(base)), 4500)
    h.show(small(base), 3000)
    h.finish()
    transients = [e for e in h.events if isinstance(e, Transient)]
    assert [t.kind for t in transients] == ["banner"]
    assert 4400 <= transients[0].end_ms - transients[0].start_ms <= 4600
    assert len(h.kept()) == 1


def test_banner_that_stays_too_long_is_kept():
    h = Harness()
    base = S.chat(LINES)
    h.show(small(base), 2000)
    h.show(small(S.banner(base)), 9000)
    h.show(small(base), 3000)
    h.finish()
    assert [type(e) for e in h.events] == [Revisit]
    assert len(h.kept()) == 2


def test_mistap_backed_out_quickly_is_removed():
    h = Harness()
    base = S.chat(LINES)
    h.show(small(base), 2000)
    h.show(small(S.other_app()), 900)
    h.show(small(base), 3000)
    h.finish()
    transients = [e for e in h.events if isinstance(e, Transient)]
    assert [t.kind for t in transients] == ["brief_detour"]
    assert len(h.kept()) == 1


def test_longer_visit_is_kept_and_return_is_not_stored_again():
    h = Harness()
    base = S.chat(LINES)
    h.show(small(base), 2000)
    h.show(small(S.cookie(base)), 3000)
    h.show(small(base), 3000)
    h.finish()
    revisits = [e for e in h.events if isinstance(e, Revisit)]
    assert len(revisits) == 1 and revisits[0].same_as == "f1"
    assert 2900 <= revisits[0].away_ms <= 3100
    assert len(h.kept()) == 2


def test_transients_can_be_kept_when_dropping_is_off():
    config = DetectionConfig(drop_transients=False)
    detector = ChangeDetector(config)
    tracker = StateTracker(config, 0)
    base = S.chat(LINES)
    kinds = []
    now = 0
    count = 0
    for image, duration in ((base, 2000), (S.other_app(), 900), (base, 3000)):
        end = now + duration
        while now < end:
            for output in detector.tick(now) + detector.on_frame(make_frame(small(image), now)):
                if isinstance(output, StoreRequest):
                    verdict = tracker.classify(output, detector.analyzer)
                    if isinstance(verdict, NewState):
                        count += 1
                        tracker.register(output, f"f{count}")
                    elif isinstance(verdict, Transient):
                        kinds.append((verdict.kind, verdict.drop_ids, verdict.kept_ids))
                elif not isinstance(output, (MotionSpan, PromoteLast)):
                    tracker.note_motion_start(output.ts_ms)
            now += 33
    assert kinds == [("brief_detour", [], ["f2"])]


def test_resolution_change_starts_a_new_baseline():
    h = Harness()
    h.show(small(S.chat(LINES)), 1000)
    wide = S.shrink(S.chat(LINES), 720)
    h._handle(h.detector.on_frame(make_frame(wide, h.now)))
    assert [trig for _, _, trig in h.stored] == ["initial", "resized"]


def test_snapshot_returns_the_screen_that_settled_during_a_storage_pause():
    detector = ChangeDetector(DetectionConfig())
    base = small(S.chat(LINES))
    changed = small(S.chat(LINES + ["Agent: new line"]))
    initial = [o for o in detector.on_frame(make_frame(base, 0)) if isinstance(o, StoreRequest)]
    detector.note_written(initial[0])
    assert detector.snapshot() is None
    detector.on_frame(make_frame(changed, 100))
    # The settled frame is written and then discarded when storage runs out,
    # so the reference moved past a screen that never reached the disk.
    outputs = detector.tick(1000)
    settled = [o for o in outputs if isinstance(o, StoreRequest)]
    assert settled
    recovered = detector.snapshot()
    assert recovered is not None and recovered.frame.ts_ms == 100
    detector.note_written(recovered)
    assert detector.snapshot() is None


def test_snapshot_after_a_pause_with_nothing_written_keeps_the_screen():
    detector = ChangeDetector(DetectionConfig())
    base = small(S.chat(LINES))
    detector.on_frame(make_frame(base, 0))
    # Every write during the pause was suppressed, so nothing survives.
    recovered = detector.snapshot()
    assert recovered is not None and recovered.frame.ts_ms == 0


def test_the_screen_that_settled_during_a_storage_pause_is_kept(home):
    """A state that appears while storage is full must still reach the bundle."""
    from screen_timeline.config import Config
    from screen_timeline.delivery import DeliveryManager
    from screen_timeline.session import LEVEL_CRITICAL, LEVEL_OK, SessionWriter
    from screen_timeline.sinks import build_sinks
    from screen_timeline.store import Store

    config = Config()
    config.storage.data_dir = str(home / "sessions")
    store = Store(home / "queue.db")
    delivery = DeliveryManager(store, build_sinks([]))
    writer = SessionWriter(config, store, delivery, "s1", True, 0)
    writer.begin()
    writer.on_frame(make_frame(small(S.chat(LINES)), 0))
    writer.set_storage_level(LEVEL_CRITICAL, 100)
    writer.on_frame(make_frame(small(S.chat(LINES + ["Agent: new line"])), 1000))
    writer.tick(2000)
    assert writer.stats.frames_suppressed == 1, "the settled state had to wait for space"
    assert writer.stats.frames_stored == 1

    writer.set_storage_level(LEVEL_OK, 4000)

    assert writer.stats.frames_stored == 2, "the paused state is lost when storing resumes"
    files = sorted((writer.dir / "frames").iterdir())
    assert len(files) == 2


def test_a_transient_dropped_from_disk_does_not_hide_the_screen_from_recovery():
    """A frame that was erased must not count as the state on disk."""
    detector = ChangeDetector(DetectionConfig())
    first = small(S.chat(LINES))
    second = small(S.chat(LINES + ["Agent: new line"]))
    initial = [o for o in detector.on_frame(make_frame(first, 0)) if isinstance(o, StoreRequest)][0]
    detector.note_written(initial)
    detector.on_frame(make_frame(second, 100))
    settled = [o for o in detector.tick(1000) if isinstance(o, StoreRequest)][0]
    detector.note_written(settled)

    # The excursion to the second screen was a banner and has been deleted.
    detector.note_dropped(initial.small)

    recovered = detector.snapshot()
    assert recovered is not None, "the screen on display is not on disk any more"
    assert recovered.frame.ts_ms == 100


def test_masking_leaves_the_source_frame_untouched():
    """A small screen is analysed without subsampling, so the mask must copy."""
    from screen_timeline.detector import Analyzer

    image = S.shrink(S.chat(LINES), 270)
    frame = make_frame(image, 0)
    analyzer = Analyzer(frame.width, frame.height, DetectionConfig())
    assert analyzer.step == 1 and analyzer._has_ignored, "the test needs an unsampled, masked analysis"
    before = frame.luma.copy()
    small_image = analyzer.small(frame)
    assert (frame.luma == before).all(), "masking must not write into the captured frame"
    assert small_image[0].sum() == 0, "ignored rows are still zeroed in the comparison image"
    small_image[100, 100] = 255
    assert (frame.luma == before).all(), "the comparison image must not alias the frame"


def test_region_ignores_stray_pixels():
    from screen_timeline.detector import Analyzer

    config = DetectionConfig()
    base = small(S.chat(LINES))
    banner = small(S.banner(S.chat(LINES)))
    stray = banner.copy()
    stray[1100:1102, 500:502] = 0
    analyzer = Analyzer(540, 1200, config)
    _, box = analyzer.fraction_and_box(analyzer.small(make_frame(base, 0)), analyzer.small(make_frame(stray, 0)))
    assert box is not None and box[3] <= 0.25
