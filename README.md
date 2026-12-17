<div align="center">

# Termux Video Splitter

### Turn Android videos and screen activity into compact, useful visual timelines.

Extract frames, shrink recordings with H.265, or capture only the moments when your screen changes.
Run the tools from Termux and keep session bundles on-device or deliver them to your own storage.

[![Stars](https://img.shields.io/github/stars/usemanusai/Termux-Video-Splitter?style=for-the-badge)](https://github.com/usemanusai/Termux-Video-Splitter/stargazers)
[![Forks](https://img.shields.io/github/forks/usemanusai/Termux-Video-Splitter?style=for-the-badge)](https://github.com/usemanusai/Termux-Video-Splitter/network/members)
[![Release downloads](https://img.shields.io/github/downloads/usemanusai/Termux-Video-Splitter/total?label=release%20downloads&style=for-the-badge)](https://github.com/usemanusai/Termux-Video-Splitter/releases)
[![License](https://img.shields.io/github/license/usemanusai/Termux-Video-Splitter?style=for-the-badge)](LICENSE)

</div>

> **Download count, clarified:** GitHub currently has no published releases, so release-asset downloads total **0**. GitHub does not expose a public count of repository ZIP downloads or clones; those traffic statistics are available only to repository administrators. The download badge measures release assets, not clones or downloads of `full.zip`.

## What this project does

Termux Video Splitter provides two related ways to turn screen recordings into a smaller, more useful set of visual records:

1. **Work with an existing video.** Find videos on the phone, extract screenshots at a chosen interval, re-encode a video as H.265, or import it into the smart timeline processor.
2. **Record screen changes live.** Capture settled screen states, selected samples during continuous activity, and touch events. The recorder builds a self-contained session bundle rather than keeping an uninterrupted video.

The project is designed for long recordings and unreliable mobile connections: the live recorder filters noise and brief transients, journals its work, recovers interrupted sessions, and retries file delivery after restarts.

## Features

### Existing-video workflow

- Scans the Termux home directory and shared Android storage for common video formats: MP4, M4V, MOV, MKV, WebM, 3GP, and AVI.
- Sorts discovered videos by modification time so recent recordings are easy to choose.
- Extracts JPEG screenshots at a configurable interval (500 ms by default).
- Re-encodes video to H.265/HEVC in MP4, with CRF 18, CRF 22, or a custom CRF from 0 to 51.
- Preserves video and audio tracks, copies compatible audio where possible, and converts unsupported audio to AAC.
- Checks the completed encode's streams and duration before keeping it.
- Can shrink a video and extract screenshots from the original in one pass through the menu.
- Offers a smart-timeline import option for reducing an existing recording to a change-based session bundle.

### Live screen timeline

- Stores a screenshot when the display changes and settles, instead of saving every frame of a continuous video.
- Samples ongoing activity at a configurable interval and filters small, regular noise such as a blinking cursor.
- Can ignore status-bar regions and remove short-lived notifications or accidental detours as transients.
- Records touches with timestamps and screen coordinates; touch visualization can also be enabled.
- Detects repeated screens and records a return to the existing frame rather than duplicating the image.
- Pauses storage safely when free space is low and records that gap in the timeline.
- Recovers interrupted sessions after a crash or power loss; an optional Termux:Boot hook can resume recording after reboot.
- Uses a durable SQLite delivery queue with retries and only cleans up local files after enabled destinations confirm delivery.
- Captures through wireless ADB or root, with reconnection logic for changing ADB ports and device restarts.

### Session bundles, destinations, and dashboard

A finished session is a portable folder that describes itself. It includes a readable `README.md`, `TIMELINE.md`, a `manifest.json`, a line-delimited `timeline.jsonl`, and the referenced screenshots under `frames/`.

Configure one or more delivery destinations from the interactive settings menu:

| Destination | Use |
| --- | --- |
| `local` | Copy sessions to a folder on the phone or an SD card. |
| `rclone` | Send sessions to a cloud or remote storage supported by rclone, such as Drive, S3, or Dropbox. |
| `ssh` | Copy to a laptop or server over SSH/rsync. |
| `http` | Upload to a server running the included receiver. |
| `telegram` | Send session files to a chat, group, or channel through a bot. |
| `email` | Deliver files using SMTP. |

The included web dashboard browses a session library, displays screenshots on a filterable timeline, and supports dataset and skill-style exports. It can also accept uploaded session bundles.

## Quick start on Android

Install [Termux](https://termux.dev/) on the Android device, then clone this repository in Termux:

```bash
pkg update -y
pkg install -y git
git clone https://github.com/usemanusai/Termux-Video-Splitter.git
cd Termux-Video-Splitter
chmod +x setup_and_extract.sh
./setup_and_extract.sh
```

The launcher checks for and installs the required Termux packages when needed (`ffmpeg`, `python`, `opencv-python`, `findutils`, `ncurses-utils`, and `android-tools`). It may prompt you to grant Termux shared-storage access.

At the first menu, choose:

- **Work with an existing video** to find a video and extract screenshots, shrink it, or build a smart timeline.
- **Live screen recording** to start, stop, configure, and check the delivery status of a live session.

The video workflow writes extracted frames to `~/workspace/frames` and compressed videos to `~/workspace/shrunk`.

## Live recording setup

Screen capture requires access to the Android display. Choose one of these methods in **Settings and destinations**:

- **ADB (recommended for non-rooted devices):** On Android 11 or later, enable **Developer options → Wireless debugging**, then select **Connect ADB to this phone** in the menu (or run `python -m screen_timeline setup-adb`). Pairing is normally a one-time setup; the recorder searches again when the wireless debugging connection changes.
- **Root:** Select the root capture method on a rooted device with a working `su` command.

Touch logging also requires ADB or root access. Without a configured destination, completed bundles remain in the configured session folder on the phone.

### Record from the command line

Run these commands from the repository directory:

```bash
python -m screen_timeline configure       # set capture, detection, storage, and destinations
python -m screen_timeline setup-adb        # pair/connect to this phone when using ADB
python -m screen_timeline start           # begin recording in the background
python -m screen_timeline status          # inspect recording and delivery status
python -m screen_timeline stop            # stop and finalize the session
```

Useful additional commands:

```bash
python -m screen_timeline import /path/to/recording.mp4
python -m screen_timeline test-destinations
python -m screen_timeline flush            # deliver queued files now
python -m screen_timeline retry-failed
python -m screen_timeline install-boot     # enable recovery/resume at boot
python -m screen_timeline uninstall-boot
python -m screen_timeline --help
```

For best-effort recording across reboots, install the Termux:Boot app, then enable the boot hook from the live-recording menu or with `install-boot`. The recorder keeps an interrupted session and records which session a resumed recording continues.

## Receiving sessions and using the dashboard

The receiver and dashboard run on the computer or server that will hold the session library. Python 3.8 or newer is documented for these standalone tools.

Start a receiver with a directory and shared token file:

```bash
python3 screen_timeline/receiver.py \
  --dir ~/ScreenTimeline \
  --port 8765 \
  --token-file ~/screen-timeline-token.txt
```

Start the dashboard against the same directory:

```bash
python3 dashboard.py \
  --dir ~/ScreenTimeline \
  --port 8080 \
  --token-file ~/screen-timeline-token.txt
```

Open the dashboard in a browser using the machine's address and port. Keep the token file private; configure TLS or place the services behind a trusted HTTPS reverse proxy before exposing them beyond a trusted network. See [`SCREEN_TIMELINE.md`](SCREEN_TIMELINE.md) for dashboard endpoints, bundle details, and the receiver upload workflow.

The dashboard offers:

- A session library with per-session counts and end reasons.
- An inline timeline viewer filterable by states, samples, touches, returns, removed transients, and gaps.
- Frame-by-frame navigation with `j` and `k`.
- `GET /api/session/<id>/dataset` for JSONL data with frame paths, URLs, touch events, and optional OCR text.
- `GET /api/session/<id>/skill` for a skill-style procedure reconstructed from states and touches.
- Session ZIP uploads through the browser or the authenticated `PUT /upload` endpoint.

## How smart capture works

The live recorder observes the screen continuously, but stores images selectively:

| Screen activity | Timeline result |
| --- | --- |
| A change followed by a quiet period | One settled **state** screenshot. |
| Continuous changes such as scrolling or streamed text | Periodic **sample** screenshots, followed by the final settled state. |
| A screen that has already been stored appears again | A **return** event referencing the existing image. |
| A short notification or brief accidental screen detour | Removed as a transient when transient filtering is enabled. |
| A long idle period | No repeated images are stored. |
| Storage falls below the configured safety floor | Capture pauses and the gap is recorded. |

Detection timings, sensitivity, ignored screen regions, image format and quality, storage location, and battery-stop behavior are configurable from the menu. See [`SCREEN_TIMELINE.md`](SCREEN_TIMELINE.md) for the detailed behavior and the session bundle contract.

## Requirements

### On the Android device

- Termux with the packages installed by `setup_and_extract.sh`.
- Shared-storage permission to scan Android storage for video files.
- For live screen capture: wireless ADB on Android 11+ or root access.
- For the reboot-resume hook: the Termux:Boot app.

### On the receiver or dashboard host

- Python 3.8 or newer, as documented for the standalone receiver and dashboard.
- A directory with enough free space for the session bundles.
- Network access from the phone to the receiver when using the HTTP destination.

## Tests

Run the test suite from the repository root:

```bash
python -m pytest tests
```

The tests cover ADB discovery, capture, change detection, configuration, session storage, delivery destinations and retries, the dashboard, recovery, reboot behavior, and live recording with a scripted ADB/H.264 test setup.

## Repository layout

```text
.
├── setup_and_extract.sh     # Termux launcher and existing-video menu
├── screen_timeline/         # Capture, detection, sessions, delivery, and CLI
├── dashboard.py             # Session library and web timeline
├── SCREEN_TIMELINE.md       # Detailed live-recorder and bundle documentation
├── tests/                   # Automated test suite
├── full.zip                 # Downloadable project archive
└── LICENSE                  # MIT License
```

## Project stats

| Metric | Current public status |
| --- | --- |
| GitHub stars | 0 |
| Forks | 0 |
| Open issues | 0 |
| Published releases | None |
| Downloads of release assets | 0 |
| Repository ZIP downloads and clone count | Not publicly available |

The public counters above were checked on **December 17, 2026**. The badges at the top update GitHub stars, forks, and release-asset download totals automatically. GitHub does not publish repository traffic (clone and ZIP-download) counts to unauthenticated visitors.

## License

This project is distributed under the [MIT License](LICENSE).
