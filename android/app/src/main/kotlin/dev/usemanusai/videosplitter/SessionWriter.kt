package dev.usemanusai.videosplitter

import android.os.Build
import dev.usemanusai.videosplitter.recon.AgentReconstructor
import dev.usemanusai.videosplitter.recon.FrameRecord
import dev.usemanusai.videosplitter.recon.Json
import dev.usemanusai.videosplitter.recon.ReconstructionWriter
import dev.usemanusai.videosplitter.recon.ReturnRecord
import dev.usemanusai.videosplitter.recon.SessionInput
import dev.usemanusai.videosplitter.recon.SignalExtractor
import dev.usemanusai.videosplitter.recon.Times
import dev.usemanusai.videosplitter.recon.TouchRecord
import java.io.File
import java.io.FileOutputStream

/**
 * Writes a self-describing session bundle in the same format the Termux
 * recorder and the dashboard use: `manifest.json`, `timeline.jsonl`,
 * `TIMELINE.md`, `frames/`, `ocr/`, plus the reconstruction outputs
 * (`agent_trace.jsonl`, `RECONSTRUCTION.md`, `TRANSLATION.md`,
 * `translation/<frame id>.md`).
 */
class SessionWriter(
    val dir: File,
    private val settleMs: Long,
    private val burstIntervalMs: Long,
) {
    val framesDir = dir.resolve("frames").apply { mkdirs() }
    private val ocrDir = dir.resolve("ocr").apply { mkdirs() }
    private val journal = dir.resolve("timeline.jsonl")

    private var startedMs = 0L
    private val frameRecords = mutableListOf<FrameRecord>()
    private val returns = mutableListOf<ReturnRecord>()
    private val touches = mutableListOf<TouchRecord>()
    private val counts = mutableMapOf(
        "frames" to 0, "state_frames" to 0, "sample_frames" to 0,
        "returns" to 0, "transients_removed" to 0, "touches" to 0,
    )
    private var screenWidth = 0
    private var screenHeight = 0
    private var sessionId = dir.name

    fun begin(startedMs: Long, screenWidth: Int, screenHeight: Int) {
        this.startedMs = startedMs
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

    /** Writes the frame JPEG and journals it. Returns the frame id. */
    fun writeFrame(bitmap: android.graphics.Bitmap, tMs: Long, frameClass: String): FrameRecord {
        val index = counts["frames"]!! + 1
        val frameId = "f%06d".format(index)
        val file = File(framesDir, "$frameId.jpg")
        FileOutputStream(file).use { bitmap.compress(android.graphics.Bitmap.CompressFormat.JPEG, 85, it) }
        counts["frames"] = index
        counts["${frameClass}_frames"] = counts["${frameClass}_frames"]!! + 1
        val dwell = previousStateTMs?.let { tMs - it } ?: 0
        if (frameClass == "state") previousStateTMs = tMs
        val record = FrameRecord(
            id = frameId, tMs = tMs - startedMs, frameClass = frameClass,
            file = "frames/$frameId.jpg", dwellMs = dwell,
        )
        frameRecords += record
        journalEvent(
            linkedMapOf(
                "type" to "frame",
                "t_ms" to record.tMs,
                "time" to Times.iso(startedMs + record.tMs),
                "id" to frameId,
                "file" to record.file,
                "class" to frameClass,
            ),
        )
        return record
    }

    private var previousStateTMs: Long? = null

    fun writeReturn(tMs: Long, sameAsFrameId: String, awayMs: Long) {
        counts["returns"] = counts["returns"]!! + 1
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

    /** Removes a transient frame: file deleted, journal records the removal. */
    fun dropTransient(tMs: Long, frameId: String, sameAsFrameId: String) {
        counts["transients_removed"] = counts["transients_removed"]!! + 1
        File(framesDir, "$frameId.jpg").delete()
        ocrFile(frameId).delete()
        frameRecords.removeAll { it.id == frameId }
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

    fun addTouch(tMs: Long, gesture: String, x: Float, y: Float, effect: String?) {
        counts["touches"] = counts["touches"]!! + 1
        touches += TouchRecord(tMs - startedMs, gesture, x, y, effect)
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
        ocrFile(frameId).writeText(text)
    }

    private fun ocrFile(frameId: String) = File(ocrDir, "$frameId.txt")

    /** Blocks briefly until in-flight OCR settles, then writes everything else. */
    fun finish(endMs: Long, endReason: String, awaitOcr: () -> Unit) {
        awaitOcr()
        journalEvent(
            linkedMapOf(
                "type" to "session_end",
                "t_ms" to (endMs - startedMs),
                "time" to Times.iso(endMs),
                "reason" to endReason,
            ),
        )
        // Attach OCR text to the frame records for the reconstructor.
        val framesWithText = frameRecords.map { record ->
            val text = ocrFile(record.id).takeIf { it.exists() }?.readText()
            record.copy(ocrText = text)
        }
        val lastState = framesWithText.lastOrNull { it.frameClass == "state" }
        val input = SessionInput(
            sessionId = sessionId,
            startedMs = 0,
            endedMs = endMs - startedMs,
            endReason = endReason,
            frames = framesWithText,
            returns = returns,
            touches = touches,
            deviceModel = "${Build.MANUFACTURER} ${Build.MODEL}".trim(),
            screenWidth = screenWidth,
            screenHeight = screenHeight,
        )
        val result = AgentReconstructor().reconstruct(input)

        File(dir, "agent_trace.jsonl").writeText(ReconstructionWriter.agentTraceJsonl(input, result))
        File(dir, "RECONSTRUCTION.md").writeText(ReconstructionWriter.reconstructionMarkdown(input, result))
        File(dir, "TRANSLATION.md").writeText(ReconstructionWriter.translationMarkdown(input, result))
        val translationDir = dir.resolve("translation").apply { mkdirs() }
        for (frame in framesWithText.filter { it.frameClass == "state" }) {
            translationDir.resolve("${frame.id}.md")
                .writeText(ReconstructionWriter.frameTranslation(input, frame, result))
        }
        writeManifest(endMs, endReason)
        writeTimelineMarkdown(framesWithText)
    }

    private fun writeManifest(endMs: Long, endReason: String) {
        val manifest = linkedMapOf<String, Any?>(
            "session_id" to sessionId,
            "source" to "live",
            "app" to "termux-video-splitter-apk",
            "app_version" to BuildConfigInfo.version,
            "started_ms" to 0,
            "started" to Times.iso(startedMs),
            "ended_ms" to endMs - startedMs,
            "ended" to Times.iso(endMs),
            "end_reason" to endReason,
            "device" to mapOf(
                "model" to "${Build.MANUFACTURER} ${Build.MODEL}".trim(),
                "release" to Build.VERSION.RELEASE,
                "sdk" to Build.VERSION.SDK_INT,
            ),
            "screen" to mapOf("width" to screenWidth, "height" to screenHeight),
            "detection" to mapOf(
                "settle_ms" to settleMs,
                "burst_interval_ms" to burstIntervalMs,
            ),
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

    fun countsSummary(): String =
        "frames ${counts["frames"]}, returns ${counts["returns"]}, transients ${counts["transients_removed"]}"

    private fun journalEvent(fields: LinkedHashMap<String, Any?>) {
        journal.appendText(Json.encode(fields) + "\n")
    }

    private object BuildConfigInfo {
        val version = "1.1.0"
    }
}
