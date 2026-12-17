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
deleted locally only after the last destination confirmed it. Destination names must be unique: the queue
addresses each destination by name, so the setup menu refuses a name that is already in use.

To receive uploads on a laptop or server, only `receiver.py` is needed there:

```bash
python3 receiver.py --dir ~/ScreenTimeline --port 8765 --token-file token.txt
```

## The web dashboard

On the machine that holds the sessions (the same folder `receiver.py` fills):

```bash
python3 dashboard.py --dir ~/ScreenTimeline --port 8080 --token-file token.txt
```

Open it in a browser and pass the token once as `?token=...`; a cookie keeps
it for the visit. It shows the library of sessions with their counts and how
each one ended, and a timeline viewer with the screenshots inline, filterable
by kind (states, samples, touches, returns, removed transients, gaps) and
steppable frame by frame with `j`/`k`.

Two exports turn a session into something an AI coding agent can consume
without the video, the phone, or this dashboard:

- `GET /api/session/<id>/dataset` — JSONL with one object per frame, return
  and touch. Frame objects carry `file` (the path inside the bundle) and `url` (a link
  that works on the dashboard itself), and `ocr`: the text from
  `<session>/ocr/<frame id>.txt` when an agent has written it, so the OCR
  work is a plain drop-in folder with one text file per frame.
- `GET /api/session/<id>/skill` — a SKILL.md-style procedure reconstructed
  from the timeline itself: states are the screenshots the recorder kept,
  actions are touches that changed the screen, transitions say which state
  each action led to and how often it was seen.

Sessions can also be uploaded back into the library as a zip (browser form
or `PUT /upload` with the bearer token), which is how bundles move between
machines. Large uploads stream to disk instead of memory, a damaged or
malformed zip answers with a clear 422 error instead of hanging, and staging
folders a crashed upload left behind are cleaned at startup. Like
`receiver.py`, the dashboard only needs Python 3.8.

## Reaching the phone

Android only gives the screen to the shell or root user, so from Termux that means ADB to the phone itself
(wireless debugging) or `su` on a rooted phone. Wireless debugging is the fragile part: the port changes on
every reconnect, mDNS discovery is unreliable on several Android versions, and a phone can be reachable over
USB, over a fixed port, over the port it used last time, or not at all.

So the recorder searches instead of assuming. In order, it tries:

1. the serial in the settings,
2. this phone's own serial, when Android exposes it to apps,
3. any `localhost` connection that is already up,
4. the serial that worked the last time (remembered between runs),
5. every address wireless debugging announces over mDNS,
6. the fixed `localhost:5555` fallback,
7. any other connected device, then anything listed as offline or unauthorised.

Each address is verified by running a real command on it, so an entry that merely appears in `adb devices`
is not trusted. Every path that fails is reported, with the reason, instead of a single opaque error. The
search also restarts the adb daemon when it is wedged (including a `kill-server` when that does not help).

The capture command is then verified the same way. Flags have come and gone between Android versions and OEM
builds, and `screenrecord` rejects an option it does not know rather than ignoring it, so four spellings are
tried from the richest to the leanest (bit rate and size, then no size, then no bit rate). The first one that
runs is kept. If ADB cannot reach the phone at all, root capture is tried next, and then any command you
configured yourself.

Reconnection is self-healing: every failed capture segment runs the whole search again, so a new wireless
debugging port, a restarted daemon or an Android update that dropped a flag resolves itself. When the search
lands on a different serial or falls back to root, the running session and the touch reader follow it, and
the working serial is remembered for the next start. Nothing has to be configured twice.

## Surviving power loss and reboots

A recording survives the phone dying. Nothing is trusted to luck; every step either reached the storage or
did not happen:

- Every journal event is fsynced the moment it is written, so a battery that dies mid-recording may lose the
  event being written but nothing before it. A torn last line is recognised and skipped on read.
- Frames are written to a temporary file, fsynced, then renamed into place, and the directory entry is
  flushed too. There is never a half-written screenshot.
- The delivery queue is SQLite in WAL mode with `synchronous=FULL`: a delivery confirmed to a destination is
  still confirmed after a power cut, so a confirmed file is the only kind the local cleanup will ever delete.
- The bundle documents, the status file, the settings file and the remembered ADB serial are written the
  same atomic way.
- Copies that leave the phone are made durable before they are confirmed: the local-folder destination
  fsyncs its copy, the HTTP receiver fsyncs the stored file and its directory entry, and the dashboard
  fsyncs every unpacked file before the session is moved into place. A confirmation the phone acted on
  cannot be undone by a power cut on the receiving machine.
- A frame that a crash caught between writing the file, the queue row and the journal is adopted on the
  next finalisation: it lands in the bundle and the delivery queue instead of being stranded on disk.

Recovery happens on the next start, automatically: sessions a previous run left open are finalised with the
end reason `interrupted`, their bundles are written and queued for every destination, and held frames are
released. Nothing has to be done by hand.

Recording itself resumes. While recording, the recorder keeps a small intent file that only a clean stop
clears, so a crash, a watchdog kill or a dead battery all leave "was recording" standing. The menu entry
**Resume after reboot** installs a hook for the Termux:Boot app (F-Droid) that runs on every boot: it takes
the wake lock, delivers what the interrupted session still owed, and starts a new recording whose bundle
records `resumed_from` — the session it continues. Turn it off with `storage.resume_on_boot: false` or by
removing the hook with `python -m screen_timeline uninstall-boot`.

A battery that drains while recording is stopped cleanly before the phone dies: when `termux-battery-status`
reports the configured percentage (default 5, `capture.battery_stop_percent`) while discharging, the
recorder writes a `battery_stop` event into the timeline, finishes the session with the end reason
`battery low` (a complete session, marked as a deliberate stop), and starts delivering while there is
still power to do it.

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
- Screen capture needs either wireless ADB connected to the phone itself (menu: **Connect ADB to this phone**,
  or `screen_timeline setup-adb`) or a rooted phone (`su`), because Android only gives screen access to the
  shell or root user. Discovery and capture then work without further input, see **Reaching the phone**.
- Touch logging reads the kernel input stream, so it also needs one of those two.

## Tests

```bash
python -m pytest tests
```

The suite covers change detection and noise classification, the capture stream, all destinations, the
delivery queue, the bundle, configuration, the recorder's watchdog, ADB discovery against a scripted adb
client, recovery after power loss and reboot, and a full live recording driven through the real daemon with a
scripted H.264 stream standing in for the phone.
