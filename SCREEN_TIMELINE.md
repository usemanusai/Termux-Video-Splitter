# Screen Timeline

A live screen recorder for Termux that keeps **one screenshot per real screen change** instead of a video,
with millisecond timestamps, a touch log, and a self-describing bundle that any AI agent can read without
further context.

Start it from the Termux menu (**Live screen recording**) or from the command line:

```bash
python -m screen_timeline start          # record in the background
python -m screen_timeline status         # what is happening right now
python -m screen_timeline stop           # stop and write the bundle
python -m screen_timeline import FILE    # reduce an existing recording instead
```

Everything lives under `screen_timeline/`; the menu entry point is `setup_and_extract.sh`.

## What it keeps, and what it throws away

The screen is observed continuously, but a screenshot is stored only when the screen actually changed:

| Situation | What is stored |
|---|---|
| The screen changed, then stood still for `settle_ms` (400 ms) | one **state** screenshot of the settled screen |
| The screen kept changing without pause (streamed text, scrolling, video) | one **sample** every `burst_interval_ms` (1000 ms), plus the final settled state |
| Nothing changed for a second, a minute or six hours | nothing at all |
| A blinking cursor or a counting timer | nothing: too small and too regular to be content |
| The status bar clock, battery or signal changed | nothing: inside the ignored top strip |
| A notification banner dropped over the screen and went away | nothing: removed as a transient |
| A mis-tap opened another screen and was backed out in time | nothing: removed as a transient |
| The screen returned to a screenshot already stored | a **return** entry pointing at the existing file, no duplicate image |
| Storage ran critically low | storing pauses, and the pause is recorded in the timeline |

There is no size cap and no retention limit. Including one would eventually delete the part of the session
that mattered, so the recorder only reclaims space from files that every configured destination has already
confirmed, and it protects the phone from filling up with a soft and a hard free-space floor.

## Where the files go

Destinations are configured from the menu (**Settings and destinations**) and can be combined:

| Type | What it does |
|---|---|
| `local` | copies into a folder on the phone or an SD card |
| `rclone` | any storage rclone supports (Drive, S3, Dropbox, …) |
| `ssh` | a laptop or server over SSH using rsync |
| `http` | a server pipeline that accepts authenticated uploads; run `receiver.py` there |
| `telegram` | a bot posting to a chat, group or channel, frames as albums |
| `email` | SMTP messages with the files attached |

Every destination receives the same `<session id>/<relative path>` layout, so the bundle is identical
everywhere. Deliveries are queued in SQLite, retried with exponential backoff, and survive restarts; a file is
deleted locally only after the last destination confirmed it.

To receive uploads on a laptop or server, only `receiver.py` is needed there:

```bash
python3 receiver.py --dir ~/ScreenTimeline --port 8765 --token-file token.txt
```

## The bundle

Each session folder is complete on its own and never mentions the recording it came from:

| File | Contents |
|---|---|
| `README.md` | explains every term, the detection settings, and how to read the rest |
| `TIMELINE.md` | the session as a readable chronological list |
| `timeline.jsonl` | the same content as one JSON object per line |
| `manifest.json` | the facts and settings as structured data |
| `frames/` | the screenshots, referenced from the timeline by path |

This is the contract for any consumer, human or AI: `manifest.json` plus `timeline.jsonl` plus `frames/`
describes the session without needing this file, the code, or the original video.

## Requirements

- Termux with `ffmpeg`, `python`, `opencv-python` and `android-tools` (the menu installs these).
- Screen capture needs either wireless ADB connected to the phone itself (`screen_timeline setup-adb`) or a
  rooted phone (`su`), because Android only gives screen access to the shell or root user.
- Touch logging reads the kernel input stream, so it also needs one of those two.

## Tests

```bash
python -m pytest tests
```

The suite covers change detection and noise classification, the capture stream, all destinations, the
delivery queue, the bundle, configuration, the recorder's watchdog, and a full live recording driven through
the real daemon with a scripted H.264 stream standing in for the phone.
