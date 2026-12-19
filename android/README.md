# Screen Timeline APK

A signed Android app that owns the whole pipeline directly on the phone, with no
Termux, ADB, or root dependency:

1. **Capture** — a foreground service mirrors the screen through MediaProjection
   and polls frames every 250 ms.
2. **Detect** — the frame change detector (a Kotlin port of the Termux
   recorder's semantics, in `core/`) keeps one screenshot per settled change,
   samples continuous activity once per burst interval, records returns to
   earlier screens, filters blinking-cursor noise and the status-bar strip, and
   removes short excursions as transients.
3. **Translate** — every stored screenshot is OCR'd on-device (ML Kit text
   recognition, fully offline) into `ocr/<frame id>.txt`.
4. **Reconstruct** — on stop, the agent-session reconstruction engine reads the
   OCR text of every frame and writes:
   - `agent_trace.jsonl` — one event per reconstructed fact: harness verdict,
     harness sightings, workflow steps, user prompts, thinking spans, tool
     calls, and honest unknowns
   - `RECONSTRUCTION.md` — which agentic AI harness ran (with evidence frame
     ids and confidence), the workflow split into steps, the tool inventory,
     the thinking/thought spans, and what could not be determined
   - `TRANSLATION.md` + `translation/<frame id>.md` — the screenshot-by-
     screenshot translation: every state frame with its full OCR text, the
     commands and tools visible on it, and the harness it showed
   - the same `manifest.json`, `timeline.jsonl`, `TIMELINE.md`, `frames/`
     bundle the Termux recorder and the dashboard already read

Every claim in the reconstruction cites the frame whose pixels it was read
from; nothing is guessed.

## Building

```bash
export ANDROID_HOME=/path/to/android-sdk   # platform 34, build-tools 34
cd android
gradle :app:assembleRelease                # produces app-release-unsigned.apk
```

Sign it with your own keystore:

```bash
zipalign -f -p 4 app/build/outputs/apk/release/app-release-unsigned.apk aligned.apk
apksigner sign --ks your.keystore --out ScreenTimeline.apk aligned.apk
```

## Module layout

- `core/` — pure Kotlin, no Android dependencies: `FrameChangeDetector`, the
  reconstruction engine (`AgentReconstructor`, `SignalExtractor`,
  `HarnessRegistry`, `ReconstructionWriter`), and the frames pipeline
  (`figma/`: scene-cut detection, frame planning, strip geometry, manifest and
  backend protocol), covered by JVM unit tests.
- `app/` — the Android application: `CaptureService` (MediaProjection capture,
  OCR, bundle writing), `FramesService` (analysis and filmstrip export),
  `MainActivity` (the two tabs, session list, zip and share).

## Video → frames tab

The second tab turns a video into a horizontal filmstrip sized to the video's
native aspect ratio — the artefact [video-to-figma](https://github.com/MarkKnd/video-to-figma)
builds inside Figma, produced on the phone instead:

1. **Source** — pick a video file, or paste a link.
2. **Analyze** — samples the video on-device and reports resolution, duration
   and how many scene cuts it found, then suggests a frame plan.
3. **Settings** — scene cuts or every-N-seconds, a frame budget, and a quality
   long edge (720/1080/1440/1920/2160, or auto).
4. **Destination page** — a folder under `figma-frames/<page>/`; a new export
   never overwrites an earlier one.
5. **Guard** — a plan that would produce no frames is refused before any work
   starts, with the reason.
6. **Horizontal stack** — frames are exported at the video's aspect ratio,
   scaled to the chosen long edge and never upscaled past the source.
7. **Duplicate check** — the page is scanned for earlier exports whose source
   fingerprint matches, and the count is reported before and after exporting.

Scene detection is the on-device stand-in for the backend's PySceneDetect pass:
frames are sampled roughly 180 times across the video, downscaled to luminance
signatures, and a cut is recorded where consecutive frames differ enough to be a
new scene rather than motion (`CutConfig.threshold`, default 0.18).

### Links that need a backend

An MP4/WebM/MOV URL downloads and processes on the phone. YouTube, X and Vimeo
links cannot: resolving them needs yt-dlp. Point the tab's **Backend** field at a
running video-to-figma backend (`./backend/run.sh`, port 8765) and the tab uses
its `/analyze` and `/extract` endpoints instead, downloading the frames the
backend produces. The backend address is stored in the app's own preferences and
recorded in the export's `manifest.json`.

The backend serves plain HTTP on a local address, so the app ships a network
security config that permits cleartext (`res/xml/network_security_config.xml`).
Capture, OCR, reconstruction and frame extraction all run on-device; the only
traffic is what you point the app at — the backend, a direct media link, or the
optional vision endpoint. Because cleartext is allowed, the vision client
refuses a plaintext base URL unless it points at the local machine, so an API
key never leaves over HTTP. Direct-media links keep working on their own path:
a configured backend never captures an ordinary MP4/WebM URL.

### What an export contains

```text
figma-frames/<page>/<job id>/
├── frames/frame-0001.jpg …
├── manifest.json    # source fingerprint, video geometry, plan, strip geometry, frames
└── FILMSTRIP.md     # the same, readable, plus any earlier exports of this video
```

`Share filmstrip (.zip)` packages the folder for transfer.

## Not in this version

- Touch logging on-device (the Termux recorder still covers this over ADB or
  root); the bundle format already carries touches when present.

## Vision translation (optional)

Beyond the always-on offline OCR, the app can send every stored screenshot to
an OpenAI-compatible vision endpoint (OpenAI, OpenRouter, or a local server
speaking the chat-completions schema). Configure it in the app's **Vision
settings** screen: base URL, model (default `gpt-4o-mini`), and API key. The
key is stored only in the app's private preferences, is never logged, and is
never written into a session bundle — `manifest.json` records only the model
name and that vision was enabled.

Per state frame the vision pass returns structured JSON: the harness shown on
screen, a summary, the complete visible text transcribed (expanded thinking
panels included), notable UI elements, and visible/offered actions. The
reconstruction fuses the two reads per frame:

- harness attribution uses whichever read scored higher (OCR signatures vs the
  model's harness identification),
- tool calls, thinking spans and prompts are mined from both the OCR text and
  the vision transcription,
- each frame's translation file gets a "Vision translation" section, and
- frames whose vision call failed fall back to OCR and are reported in the
  reconstruction's "what could not be determined" section.

Cost and bandwidth scale with the number of stored state frames, not with the
recording's length — the change detector already deduplicates unchanged
screens. Frames are analyzed serially in the background during recording, and
finalize waits (bounded) for stragglers before writing the bundle.
- Reconstruction quality depends on the OCR text; frames where OCR read
  nothing are reported as untranslated unknowns rather than invented.
