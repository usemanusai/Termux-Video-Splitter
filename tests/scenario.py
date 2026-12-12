"""A scripted phone session used by the end-to-end tests.

The script is a list of (time in ms, screen image). It contains the kinds of
behaviour the recorder has to handle: idle stretches, a loading spinner, a
notification banner, a mis-tap that is backed out, streamed text, a blinking
cursor and a consent banner that is dismissed.
"""

from __future__ import annotations

import subprocess

import numpy as np

import screens as S

BASE_LINES = ["User: run the test suite", "Agent: thinking...", "Agent: reading files in src/"]
END_MS = 47_000


def build(width: int = 540) -> list[tuple[int, np.ndarray]]:
    def shot(img: np.ndarray) -> np.ndarray:
        return S.shrink(img, width)

    steps: list[tuple[int, np.ndarray]] = []
    a = S.chat(BASE_LINES)
    b = S.chat(BASE_LINES + ["Agent: running pytest -q"])
    c = S.chat(BASE_LINES + ["Agent: running pytest -q", "Agent: 42 passed in 3.1 s"])
    steps.append((0, shot(a)))
    steps.append((3000, shot(b)))
    # Loading spinner for five seconds, then the result appears.
    for index, t in enumerate(range(8000, 13000, 100)):
        steps.append((t, shot(S.spinner(b, (index * 36) % 360, r=60))))
    steps.append((13000, shot(c)))
    # Notification banner over the top for 4.5 seconds.
    steps.append((16000, shot(S.banner(c))))
    steps.append((20500, shot(c)))
    # Mis-tap opens another screen, backed out after 0.9 seconds.
    steps.append((24000, shot(S.other_app())))
    steps.append((24900, shot(c)))
    # Streamed answer: a new line every 250 ms for six seconds.
    lines = BASE_LINES + ["Agent: running pytest -q", "Agent: 42 passed in 3.1 s"]
    for index, t in enumerate(range(27000, 33000, 250)):
        lines = lines + [f"Agent: step {index + 1} wrote module_{index + 1}.py"]
        steps.append((t, shot(S.chat(lines))))
    e = S.chat(lines)
    # Blinking cursor for five seconds.
    for index, t in enumerate(range(36000, 41000, 500)):
        steps.append((t, shot(S.cursor(e, 900, 2300) if index % 2 == 0 else e)))
    steps.append((41000, shot(e)))
    # Consent banner appears and is dismissed three seconds later.
    steps.append((42000, shot(S.cookie(e))))
    steps.append((45000, shot(e)))
    return steps


def write_h264(steps: list[tuple[int, np.ndarray]], path: str, all_intra: bool = False) -> list[int]:
    """Encode one access unit per step, as a screen encoder would, and return the send times."""
    height, width = steps[0][1].shape[:2]
    gop = "1" if all_intra else "300"
    process = subprocess.Popen(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}", "-r", "30", "-i", "-",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-g", gop,
            "-x264-params", "bframes=0:rc-lookahead=0:sync-lookahead=0:sliced-threads=0:threads=1:aud=0:scenecut=0",
            "-f", "h264", path,
        ],
        stdin=subprocess.PIPE,
    )
    assert process.stdin is not None
    for _, image in steps:
        process.stdin.write(image.tobytes())
    process.stdin.close()
    if process.wait() != 0:
        raise RuntimeError("ffmpeg could not encode the scenario")
    return [t for t, _ in steps]


def write_mp4(steps: list[tuple[int, np.ndarray]], path: str, fps: int = 30, end_ms: int = END_MS) -> None:
    """Encode the scenario as an ordinary constant-frame-rate screen recording."""
    height, width = steps[0][1].shape[:2]
    process = subprocess.Popen(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", path,
        ],
        stdin=subprocess.PIPE,
    )
    assert process.stdin is not None
    index = 0
    frame_count = end_ms * fps // 1000
    for number in range(frame_count):
        t = number * 1000 / fps
        while index + 1 < len(steps) and steps[index + 1][0] <= t:
            index += 1
        process.stdin.write(steps[index][1].tobytes())
    process.stdin.close()
    if process.wait() != 0:
        raise RuntimeError("ffmpeg could not encode the scenario")
