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

- `core/` — pure Kotlin, no Android dependencies: `FrameChangeDetector` and the
  reconstruction engine (`AgentReconstructor`, `SignalExtractor`,
  `HarnessRegistry`, `ReconstructionWriter`), covered by JVM unit tests.
- `app/` — the Android application: `CaptureService` (MediaProjection capture,
  OCR, bundle writing), `MainActivity` (start/stop, session list, zip and
  share a bundle).

## Not in this version

- Touch logging on-device (the Termux recorder still covers this over ADB or
  root); the bundle format already carries touches when present.
- Reconstruction quality depends on the OCR text; frames where OCR read
  nothing are reported as untranslated unknowns rather than invented.
