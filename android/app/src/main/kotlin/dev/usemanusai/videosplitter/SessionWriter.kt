package dev.usemanusai.videosplitter

import dev.usemanusai.videosplitter.recon.AgentReconstructor
import dev.usemanusai.videosplitter.recon.ConversationBuilder
import dev.usemanusai.videosplitter.recon.FrameRecord
import dev.usemanusai.videosplitter.recon.Json
import dev.usemanusai.videosplitter.recon.ReturnRecord
import dev.usemanusai.videosplitter.recon.ReconstructionWriter
import dev.usemanusai.videosplitter.recon.SessionInput
import dev.usemanusai.videosplitter.recon.SignalExtractor
import dev.usemanusai.videosplitter.recon.TouchRecord
import dev.usemanusai.videosplitter.recon.Times
import java.io.File
import java.io.FileOutputStream

/**
 * Writes the session bundle: `manifest.json`, `timeline.jsonl`,
 * `TIMELINE.md`, `frames/`, `ocr/`, plus the reconstruction outputs
 * (`agent_trace.jsonl`, `RECONSTRUCTION.md`, `TRANSLATION.md`,
 * `translation/<frame id>.md`).
 *
 * The journal is appended live so a crash still leaves a readable timeline;
 * at finalize it is rebuilt without the frames a transient retraction
 * dropped, and the counts are derived from the records actually kept.
 */
class SessionWriter(
    val dir: File,
    private val settleMs: Long,
    private val burstIntervalMs: Long,
    private val visionModel: String? = null,
    private val source: String = "live",
) {
    val framesDir = dir.resolve("frames").apply { mkdirs() }
    private val ocrDir = dir.resolve("ocr").apply { mkdirs() }
    private val visionDir = dir.resolve("vision").apply { mkdirs() }
    private val journal = dir.resolve("timeline.jsonl")

    private var startedMs = 0L

    /** Whether begin() ran; imports that never got a frame must not finalize. */
    var began = false
        private set

    /** The wall-clock origin begin() recorded. */
    var beganAt = 0L
        private set
    private val frameRecords = mutableListOf<FrameRecord>()
    private val visionByFrame = mutableMapOf<String, dev.usemanusai.videosplitter.recon.VisionAnalysis>()
    private val ocrLayoutByFrame = mutableMapOf<String, dev.usemanusai.videosplitter.recon.OcrLayout>()
    private val returns = mutableListOf<ReturnRecord>()
    private val touches = mutableListOf<TouchRecord>()
    private val journalEvents = mutableListOf<LinkedHashMap<String, Any?>>()
    private val droppedFrameIds = mutableSetOf<String>()
    private var screenWidth = 0
    private var screenHeight = 0
    private var sessionId = dir.name
    private var nextFrameIndex = 1

    /** Set when the bundle is final; late writes from background tasks are dropped. */
    @Volatile
    private var closed = false

    /** Guards drop-vs-write atomicity: a frame is either fully kept or fully dropped. */
    private val dropLock = Any()

    fun begin(startedMs: Long, screenWidth: Int, screenHeight: Int) {
        this.startedMs = startedMs
        this.beganAt = startedMs
        this.began = true
        this.screenWidth = screenWidth
        this.screenWidth = screenWidth
        this.screenHeight = screenHeight
        journal.writeText("")
        journalEvent(
            linkedMapOf(
                "type" to "session_start",
                "t_ms" to 0,
                "time" to Times.iso(startedMs),
                "screen" to mapOf("width" to screenWidth, "height" to screenHeight),
            ),
        )
    }

    /** Writes the frame JPEG and journals it. Returns the frame record. */
    fun writeFrame(bitmap: android.graphics.Bitmap, tMs: Long, frameClass: String): FrameRecord {
        // Ids are never reused, even after a transient drops an earlier frame,
        // so references in the timeline always stay meaningful.
        val frameId = "f%06d".format(nextFrameIndex++)
        val file = File(framesDir, "$frameId.jpg")
        FileOutputStream(file).use { bitmap.compress(android.graphics.Bitmap.CompressFormat.JPEG, 85, it) }
        val record = FrameRecord(
            id = frameId, tMs = tMs - startedMs, frameClass = frameClass,
            file = "frames/$frameId.jpg",
        )
        frameRecords += record
        journalEvent(
            linkedMapOf(
                "type" to "frame",
                "t_ms" to record.tMs,
                "time" to Times.iso(tMs),
                "id" to frameId,
                "file" to record.file,
                "class" to frameClass,
            ),
        )
        return record
    }

    fun writeReturn(tMs: Long, sameAsFrameId: String, awayMs: Long) {
        returns += ReturnRecord(tMs - startedMs, sameAsFrameId, awayMs)
        journalEvent(
            linkedMapOf(
                "type" to "return",
                "t_ms" to (tMs - startedMs),
                "time" to Times.iso(tMs),
                "same_as" to sameAsFrameId,
                "away_ms" to awayMs,
            ),
        )
    }

    /** Removes a transient frame: artifacts deleted, journal records the removal. */
    fun dropTransient(tMs: Long, frameId: String, sameAsFrameId: String) {
        synchronized(dropLock) {
            if (!droppedFrameIds.add(frameId)) return
            File(framesDir, "$frameId.jpg").delete()
            ocrFile(frameId).delete()
            File(ocrDir, "$frameId.json").delete()
            File(visionDir, "$frameId.json").delete()
            synchronized(visionByFrame) { visionByFrame.remove(frameId) }
            synchronized(ocrLayoutByFrame) { ocrLayoutByFrame.remove(frameId) }
            frameRecords.removeAll { it.id == frameId }
        }
        journalEvent(
            linkedMapOf(
                "type" to "transient",
                "t_ms" to (tMs - startedMs),
                "time" to Times.iso(tMs),
                "kind" to "short_excursion",
                "same_as" to sameAsFrameId,
                "dropped" to listOf(frameId),
            ),
        )
    }

    fun addTouch(tMs: Long, gesture: String, x: Float?, y: Float?, effect: String?) {
        touches += TouchRecord(tMs - startedMs, gesture, x ?: 0f, y ?: 0f, effect, coordsKnown = x != null && y != null)
        journalEvent(
            linkedMapOf(
                "type" to "touch",
                "t_ms" to (tMs - startedMs),
                "time" to Times.iso(tMs),
                "gesture" to gesture,
                "x" to x,
                "y" to y,
                "effect" to effect,
            ),
        )
    }

    fun writeOcr(frameId: String, text: String) {
        if (closed) return
        synchronized(dropLock) {
            if (frameId in droppedFrameIds) return
            ocrFile(frameId).writeText(text)
        }
    }

    /** Stores a vision analysis both on disk (bundle) and in memory (reconstruction). */
    fun writeVision(frameId: String, analysis: dev.usemanusai.videosplitter.recon.VisionAnalysis) {
        if (closed) return
        synchronized(dropLock) {
            if (frameId in droppedFrameIds) return
            synchronized(visionByFrame) { visionByFrame[frameId] = analysis }
            File(visionDir, "$frameId.json").writeText(VisionCodec.toJson(analysis))
        }
    }

    /** Stores the structured OCR layout alongside the plain text. */
    fun writeOcrLayout(frameId: String, layout: dev.usemanusai.videosplitter.recon.OcrLayout) {
        if (closed) return
        synchronized(dropLock) {
            if (frameId in droppedFrameIds) return
            synchronized(ocrLayoutByFrame) { ocrLayoutByFrame[frameId] = layout }
            val lines = layout.lines.map {
                linkedMapOf<String, Any?>(
                    "text" to it.text, "x" to it.x, "y" to it.y,
                    "w" to it.width, "h" to it.height,
                )
            }
            File(ocrDir, "$frameId.json").writeText(
                Json.encode(linkedMapOf("width" to layout.width, "height" to layout.height, "lines" to lines)) + "\n",
            )
        }
    }

    fun countsSummary(): String {
        val kept = frameRecords.size
        return "frames $kept, returns ${returns.size}, transients ${droppedFrameIds.size}"
    }

    private fun ocrFile(frameId: String) = File(ocrDir, "$frameId.txt")

    /** Blocks briefly until in-flight OCR settles, then writes everything else. */
    fun finish(endMs: Long, endReason: String, awaitOcr: () -> Unit) {
        awaitOcr()
        closed = true
        journalEvent(
            linkedMapOf(
                "type" to "session_end",
                "t_ms" to (endMs - startedMs),
                "time" to Times.iso(endMs),
                "reason" to endReason,
            ),
        )
        rebuildJournal()

        // Dwell is measured from each state's own appearance to the next kept
        // frame; the last state runs to the end of the session. OCR text and
        // vision analyses are attached here from their files / memory.
        synchronized(visionByFrame) { }
        val keptFrames = frameRecords.sortedBy { it.tMs }.map { record ->
            val ocr = ocrFile(record.id).takeIf { file -> file.exists() }?.readText()
            val vision = synchronized(visionByFrame) { visionByFrame[record.id] }
                ?: VisionCodec.fromJson(File(visionDir, "${record.id}.json").takeIf { f -> f.exists() }?.readText().orEmpty())
            val layout = synchronized(ocrLayoutByFrame) { ocrLayoutByFrame[record.id] }
            record.copy(ocrText = ocr, vision = vision, ocrLayout = layout)
        }
        val withDwell = keptFrames.mapIndexed { index, record ->
            if (record.frameClass != "state") {
                record
            } else {
                val nextTMs = keptFrames.getOrNull(index + 1)?.tMs ?: (endMs - startedMs)
                record.copy(dwellMs = (nextTMs - record.tMs).coerceAtLeast(0))
            }
        }
        val input = SessionInput(
            sessionId = sessionId,
            startedMs = 0,
            wallClockStartMs = startedMs,
            endedMs = endMs - startedMs,
            endReason = endReason,
            frames = withDwell,
            returns = returns,
            touches = touches,
            deviceModel = "${android.os.Build.MANUFACTURER} ${android.os.Build.MODEL}".trim(),
            screenWidth = screenWidth,
            screenHeight = screenHeight,
        )
        val result = AgentReconstructor().reconstruct(input)

        File(dir, "agent_trace.jsonl").writeText(ReconstructionWriter.agentTraceJsonl(input, result))
        File(dir, "conversation.jsonl").writeText(ConversationBuilder.toJsonl(ConversationBuilder.build(input, result.signals)))
        File(dir, "RECONSTRUCTION.md").writeText(ReconstructionWriter.reconstructionMarkdown(input, result))
        File(dir, "TRANSLATION.md").writeText(ReconstructionWriter.translationMarkdown(input, result))
        val translationDir = dir.resolve("translation").apply { mkdirs() }
        for (frame in withDwell.filter { it.frameClass == "state" }) {
            translationDir.resolve("${frame.id}.md")
                .writeText(ReconstructionWriter.frameTranslation(input, frame, result))
        }
        writeManifest(endMs, endReason, withDwell)
        writeTimelineMarkdown(withDwell)
    }

    /** Rewrites timeline.jsonl without the frame events that were dropped. */
    private fun rebuildJournal() {
        val kept = journalEvents.filter { event ->
            !(event["type"] == "frame" && event["id"] in droppedFrameIds)
        }
        journal.writeText(kept.joinToString("") { Json.encode(it) + "\n" })
    }

    private fun writeManifest(endMs: Long, endReason: String, keptFrames: List<FrameRecord>) {
        val counts = mapOf(
            "frames" to keptFrames.size,
            "state_frames" to keptFrames.count { it.frameClass == "state" },
            "sample_frames" to keptFrames.count { it.frameClass == "sample" },
            "returns" to returns.size,
            "transients_removed" to droppedFrameIds.size,
            "touches" to touches.size,
        )
        val manifest = linkedMapOf<String, Any?>(
            "session_id" to sessionId,
            "source" to source,
            "app" to "termux-video-splitter-apk",
            "app_version" to "1.6.0",
            "started_ms" to 0,
            "started" to Times.iso(startedMs),
            "ended_ms" to endMs - startedMs,
            "ended" to Times.iso(endMs),
            // The fields the dashboard's session reader expects.
            "duration_ms" to (endMs - startedMs),
            "started_at" to Times.iso(startedMs),
            "ended_at" to Times.iso(endMs),
            "complete" to (endReason == "stopped by user"),
            "end_reason" to endReason,
            "device" to mapOf(
                "model" to "${android.os.Build.MANUFACTURER} ${android.os.Build.MODEL}".trim(),
                "release" to android.os.Build.VERSION.RELEASE,
                "sdk" to android.os.Build.VERSION.SDK_INT,
            ),
            "screen" to mapOf("width" to screenWidth, "height" to screenHeight),
            "detection" to mapOf(
                "settle_ms" to settleMs,
                "burst_interval_ms" to burstIntervalMs,
            ),
            "vision" to if (visionModel != null) {
                // The API key is deliberately never written into a bundle.
                mapOf("enabled" to true, "model" to visionModel)
            } else {
                mapOf("enabled" to false)
            },
            "counts" to counts,
        )
        File(dir, "manifest.json").writeText(Json.encode(manifest) + "\n")
    }

    private fun writeTimelineMarkdown(frames: List<FrameRecord>) {
        val out = StringBuilder()
        out.append("# Timeline: $sessionId\n\n")
        out.append("One line per kept screenshot. Full text per frame is under `translation/`.\n\n")
        for (frame in frames) {
            out.append("- `${frame.id}` at ${Times.offset(frame.tMs, 0)} (${frame.frameClass})")
            val text = frame.ocrText?.lines()?.firstOrNull { it.isNotBlank() }
            if (text != null) out.append(" — \"${text.take(100)}\"")
            out.append("\n")
        }
        File(dir, "TIMELINE.md").writeText(out.toString())
    }

    private fun journalEvent(fields: LinkedHashMap<String, Any?>) {
        journalEvents += fields
        journal.appendText(Json.encode(fields) + "\n")
    }
}
