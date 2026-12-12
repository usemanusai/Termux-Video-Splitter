from __future__ import annotations

from screen_timeline.touch import ClockMapper, GestureTracker, TouchDevice, parse_devices, parse_event_line

LISTING = """add device 1: /dev/input/event4
  name:     "gpio-keys"
  events:
    KEY (0001): KEY_VOLUMEDOWN        KEY_VOLUMEUP          KEY_POWER
  input props:
    <none>
add device 2: /dev/input/event2
  name:     "fts_ts"
  events:
    KEY (0001): BTN_TOOL_FINGER       BTN_TOUCH
    ABS (0003): ABS_MT_SLOT           : value 0, min 0, max 9, fuzz 0, flat 0, resolution 0
                ABS_MT_TOUCH_MAJOR    : value 0, min 0, max 255, fuzz 0, flat 0, resolution 0
                ABS_MT_POSITION_X     : value 0, min 0, max 1079, fuzz 0, flat 0, resolution 0
                ABS_MT_POSITION_Y     : value 0, min 0, max 2399, fuzz 0, flat 0, resolution 0
                ABS_MT_TRACKING_ID    : value 0, min 0, max 65535, fuzz 0, flat 0, resolution 0
  input props:
    INPUT_PROP_DIRECT
add device 3: /dev/input/event7
  name:     "touchpad"
  events:
    ABS (0003): ABS_MT_POSITION_X     : value 0, min 0, max 2000, fuzz 0, flat 0, resolution 0
                ABS_MT_POSITION_Y     : value 0, min 0, max 1000, fuzz 0, flat 0, resolution 0
  input props:
    INPUT_PROP_POINTER
"""

DEVICE = TouchDevice("/dev/input/event2", 0, 1079, 0, 2399)


def feed(tracker: GestureTracker, text: str):
    events = []
    for line in text.strip().splitlines():
        parsed = parse_event_line(line)
        assert parsed is not None, line
        stamp, kind, code, value = parsed
        events.extend(tracker.feed(stamp, kind, code, value))
    return events


def tracker() -> GestureTracker:
    return GestureTracker(DEVICE, lambda seconds: int(round(seconds * 1000)))


def test_touchscreen_is_found_before_other_pointer_devices():
    devices = parse_devices(LISTING)
    assert [d.path for d in devices] == ["/dev/input/event2", "/dev/input/event7"]
    assert (devices[0].max_x, devices[0].max_y) == (1079, 2399)


def test_event_line_formats():
    assert parse_event_line("[    2311.461360] EV_ABS       ABS_MT_POSITION_X    0000013f") == (
        2311.46136, "EV_ABS", "ABS_MT_POSITION_X", "0000013f",
    )
    assert parse_event_line("[   12345.678901] /dev/input/event2: EV_KEY       BTN_TOUCH            DOWN") == (
        12345.678901, "EV_KEY", "BTN_TOUCH", "DOWN",
    )
    assert parse_event_line("could not get driver version for /dev/input/mice, Not a typewriter") is None


def test_tap():
    events = feed(tracker(), """
[     100.000000] EV_ABS       ABS_MT_TRACKING_ID   00000026
[     100.000000] EV_ABS       ABS_MT_POSITION_X    0000021c
[     100.000000] EV_ABS       ABS_MT_POSITION_Y    000004b0
[     100.000000] EV_KEY       BTN_TOUCH            DOWN
[     100.000000] EV_SYN       SYN_REPORT           00000000
[     100.080000] EV_ABS       ABS_MT_TRACKING_ID   ffffffff
[     100.080000] EV_KEY       BTN_TOUCH            UP
[     100.080000] EV_SYN       SYN_REPORT           00000000
""")
    assert len(events) == 1
    tap = events[0]
    assert tap.gesture == "tap" and tap.duration_ms == 80 and tap.down_ms == 100_000
    assert abs(tap.x - 540 / 1079) < 0.001 and abs(tap.y - 1200 / 2399) < 0.001


def test_long_press_and_swipe():
    events = feed(tracker(), """
[     10.000000] EV_ABS       ABS_MT_TRACKING_ID   00000001
[     10.000000] EV_ABS       ABS_MT_POSITION_X    00000064
[     10.000000] EV_ABS       ABS_MT_POSITION_Y    00000064
[     10.000000] EV_SYN       SYN_REPORT           00000000
[     10.900000] EV_ABS       ABS_MT_TRACKING_ID   ffffffff
[     10.900000] EV_SYN       SYN_REPORT           00000000
[     12.000000] EV_ABS       ABS_MT_TRACKING_ID   00000002
[     12.000000] EV_ABS       ABS_MT_POSITION_X    0000021c
[     12.000000] EV_ABS       ABS_MT_POSITION_Y    000007d0
[     12.000000] EV_SYN       SYN_REPORT           00000000
[     12.050000] EV_ABS       ABS_MT_POSITION_Y    000005dc
[     12.050000] EV_SYN       SYN_REPORT           00000000
[     12.100000] EV_ABS       ABS_MT_POSITION_Y    000003e8
[     12.100000] EV_SYN       SYN_REPORT           00000000
[     12.150000] EV_ABS       ABS_MT_TRACKING_ID   ffffffff
[     12.150000] EV_SYN       SYN_REPORT           00000000
""")
    assert [e.gesture for e in events] == ["long_press", "swipe"]
    swipe = events[1]
    assert swipe.y > swipe.y_end and abs(swipe.x - swipe.x_end) < 0.001
    assert swipe.duration_ms == 150


def test_two_fingers_are_reported_separately():
    events = feed(tracker(), """
[     5.000000] EV_ABS       ABS_MT_SLOT          00000000
[     5.000000] EV_ABS       ABS_MT_TRACKING_ID   0000000a
[     5.000000] EV_ABS       ABS_MT_POSITION_X    00000064
[     5.000000] EV_ABS       ABS_MT_POSITION_Y    00000064
[     5.000000] EV_ABS       ABS_MT_SLOT          00000001
[     5.000000] EV_ABS       ABS_MT_TRACKING_ID   0000000b
[     5.000000] EV_ABS       ABS_MT_POSITION_X    00000320
[     5.000000] EV_ABS       ABS_MT_POSITION_Y    00000640
[     5.000000] EV_SYN       SYN_REPORT           00000000
[     5.060000] EV_ABS       ABS_MT_SLOT          00000000
[     5.060000] EV_ABS       ABS_MT_TRACKING_ID   ffffffff
[     5.060000] EV_ABS       ABS_MT_SLOT          00000001
[     5.060000] EV_ABS       ABS_MT_TRACKING_ID   ffffffff
[     5.060000] EV_SYN       SYN_REPORT           00000000
""")
    assert [e.gesture for e in events] == ["tap", "tap"]
    assert events[0].x < 0.2 and events[1].x > 0.7


def test_numeric_event_codes_are_understood():
    events = feed(tracker(), """
[     1.000000] 0003 0039 00000005
[     1.000000] 0003 0035 0000021c
[     1.000000] 0003 0036 000004b0
[     1.000000] 0000 0000 00000000
[     1.070000] 0003 0039 ffffffff
[     1.070000] 0000 0000 00000000
""")
    assert [e.gesture for e in events] == ["tap"]


def test_single_touch_panel_without_tracking_ids():
    events = feed(tracker(), """
[     1.000000] EV_ABS       ABS_MT_POSITION_X    0000021c
[     1.000000] EV_ABS       ABS_MT_POSITION_Y    000004b0
[     1.000000] EV_KEY       BTN_TOUCH            DOWN
[     1.000000] EV_SYN       SYN_REPORT           00000000
[     1.090000] EV_KEY       BTN_TOUCH            UP
[     1.090000] EV_SYN       SYN_REPORT           00000000
""")
    assert [e.gesture for e in events] == ["tap"]
    assert abs(events[0].x - 0.5) < 0.01


def test_a_repeat_tap_keeps_the_axis_the_panel_did_not_report():
    """The kernel leaves an unchanged axis out, so the slot keeps its value."""
    events = feed(tracker(), """
[     1.000000] EV_ABS       ABS_MT_TRACKING_ID   00000001
[     1.000000] EV_ABS       ABS_MT_POSITION_X    0000021c
[     1.000000] EV_ABS       ABS_MT_POSITION_Y    000004b0
[     1.000000] EV_SYN       SYN_REPORT           00000000
[     1.080000] EV_ABS       ABS_MT_TRACKING_ID   ffffffff
[     1.080000] EV_SYN       SYN_REPORT           00000000
[     2.000000] EV_ABS       ABS_MT_TRACKING_ID   00000002
[     2.000000] EV_ABS       ABS_MT_POSITION_Y    00000960
[     2.000000] EV_SYN       SYN_REPORT           00000000
[     2.080000] EV_ABS       ABS_MT_TRACKING_ID   ffffffff
[     2.080000] EV_SYN       SYN_REPORT           00000000
""")
    assert [e.gesture for e in events] == ["tap", "tap"]
    assert abs(events[1].x - 0.5) < 0.01, "the unchanged x axis must not fall back to the origin"
    assert events[1].y > 0.6


def test_clock_mapper_uses_the_smallest_delay():
    mapper = ClockMapper()
    mapper.observe(100.0, 1_000_100_050)
    mapper.observe(101.0, 1_000_101_004)
    mapper.observe(102.0, 1_000_102_030)
    assert mapper.to_wall_ms(101.0) == 1_000_101_004
    assert mapper.to_wall_ms(100.0) == 1_000_100_004
