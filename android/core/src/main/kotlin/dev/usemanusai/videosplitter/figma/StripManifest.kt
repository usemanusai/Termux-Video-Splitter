package dev.usemanusai.videosplitter.figma

import dev.usemanusai.videosplitter.recon.Json

/** Where the frames came from: a file on the phone, a direct link, or the backend. */
data class StripSource(val kind: String, val label: String, val fingerprint: String) {
    companion object {
        const val KIND_FILE = "file"
        const val KIND_URL = "url"
        const val KIND_BACKEND = "backend"
    }
}

data class StripFrame(val index: Int, val tMs: Long, val file: String)

/** Everything one export is made of, whether or not the frames were written yet. */
data class StripJob(
    val page: String,
    val jobId: String,
    val source: StripSource,
    val info: VideoInfo,
    val settings: PlanSettings,
    val plan: FramePlan,
    val layout: StripLayout,
    val generatedAtMs: Long,
    val backend: String? = null,
    val earlierExports: List<String> = emptyList(),
    val frames: List<StripFrame> = emptyList(),
    val error: String? = null,
)

/**
 * Writes the two files that describe an export: a machine-readable
 * `manifest.json` and a human-readable `FILMSTRIP.md`. Both are what makes a
 * later export able to recognise the same video on the same page — the
 * video-to-figma plugin's artefact check, done locally.
 */
object StripManifest {

    fun json(job: StripJob): String = Json.encode(
        linkedMapOf(
            "schema" to "video-to-frames/1",
            "jobId" to job.jobId,
            "page" to job.page,
            "generatedAt" to job.generatedAtMs,
            "source" to linkedMapOf(
                "kind" to job.source.kind,
                "label" to job.source.label,
                "fingerprint" to job.source.fingerprint,
            ),
            "backend" to job.backend,
            "video" to linkedMapOf(
                "durationMs" to job.info.durationMs,
                "width" to job.info.width,
                "height" to job.info.height,
                "aspectRatio" to job.info.aspectRatio,
            ),
            "plan" to linkedMapOf(
                "mode" to job.settings.mode.name.lowercase(),
                "maxFrames" to job.settings.maxFrames,
                "intervalMs" to job.settings.intervalMs,
                "longEdgePx" to job.settings.longEdgePx,
            ),
            "strip" to linkedMapOf(
                "frameCount" to job.layout.frameCount,
                "frameWidthPx" to job.layout.frameWidthPx,
                "frameHeightPx" to job.layout.frameHeightPx,
                "gapPx" to job.layout.gapPx,
                "stackWidthPx" to job.layout.stackWidthPx,
            ),
            "earlierExports" to job.earlierExports,
            "frames" to job.frames.map {
                linkedMapOf("index" to it.index, "tMs" to it.tMs, "file" to it.file)
            },
            "error" to job.error,
        ),
    )

    fun markdown(job: StripJob): String {
        val out = StringBuilder()
        out.append("# Filmstrip — ${job.page}\n\n")
        out.append("| | |\n|---|---|\n")
        out.append("| Source | ${job.source.label} (${job.source.kind}) |\n")
        out.append("| Video | ${job.info.width}×${job.info.height}, ${formatSeconds(job.info.durationMs)} |\n")
        out.append("| Plan | ${job.settings.mode.name.lowercase()}, up to ${job.settings.maxFrames} frames |\n")
        out.append("| Frames | ${job.frames.size} at ${job.layout.frameWidthPx}×${job.layout.frameHeightPx} |\n")
        out.append("| Stack | ${job.layout.stackWidthPx}px wide, ${job.layout.gapPx}px gap |\n")
        out.append("| Exported | ${job.jobId} |\n")
        if (job.backend != null) out.append("| Backend | ${job.backend} |\n")
        out.append("\n## Frames\n\n")
        out.append("| # | Time | File |\n|---|---|---|\n")
        job.frames.forEach { frame ->
            val stamp = if (frame.tMs >= 0) formatSeconds(frame.tMs) else "—"
            out.append("| ${frame.index} | $stamp | `${frame.file}` |\n")
        }
        out.append("\nDrop this folder on the video-to-figma Figma plugin, or drag the frames onto a page in\n")
        out.append("one horizontal auto-layout row at the aspect ratio above.\n")
        if (job.earlierExports.isNotEmpty()) {
            out.append("\n## Earlier exports of this video\n\n")
            job.earlierExports.forEach { out.append("- $it\n") }
        }
        if (job.error != null) out.append("\n## Failure\n\n${job.error}\n")
        return out.toString()
    }

    /** Identity of a file on the phone: name, size, and duration. */
    fun fingerprintOfFile(name: String, sizeBytes: Long, durationMs: Long): String =
        "file:${name.lowercase()}:$sizeBytes:$durationMs"

    /**
     * Identity of a link. Query strings and fragments are dropped — they carry
     * session tokens and tracking, not the video's identity — and the host is
     * compared case-insensitively.
     */
    fun fingerprintOfUrl(url: String): String {
        val trimmed = url.trim()
        val withoutFragment = trimmed.substringBefore('#')
        val withoutQuery = withoutFragment.substringBefore('?')
        val lowercased = withoutQuery.lowercase()
        val normalized = if (lowercased.startsWith("https://")) {
            "https://" + lowercased.removePrefix("https://")
        } else if (lowercased.startsWith("http://")) {
            "http://" + lowercased.removePrefix("http://")
        } else {
            lowercased
        }
        return "url:${normalized.trimEnd('/')}"
    }

    /**
     * Ids of earlier exports in [manifests] that carry the same source
     * fingerprint — the same video exported onto the same page before.
     */
    fun duplicates(manifests: List<String>, fingerprint: String): List<String> {
        val wanted = fingerprint.trim()
        if (wanted.isEmpty()) return emptyList()
        val found = ArrayList<String>()
        for (text in manifests) {
            val parsed = MiniJson.parse(text).asJsonMap() ?: continue
            val source = parsed["source"].asJsonMap() ?: continue
            val existing = source["fingerprint"].asJsonString() ?: continue
            if (existing.trim() != wanted) continue
            val id = parsed["jobId"].asJsonString() ?: continue
            found += id
        }
        return found.distinct()
    }

    /** Reads back the video metadata a previous export recorded, if it is readable. */
    fun videoInfo(manifestText: String): VideoInfo? {
        val parsed = MiniJson.parse(manifestText).asJsonMap() ?: return null
        val video = parsed["video"].asJsonMap() ?: return null
        val duration = video["durationMs"].asJsonLong() ?: return null
        val width = video["width"].asJsonInt() ?: 0
        val height = video["height"].asJsonInt() ?: 0
        return VideoInfo(duration, width, height)
    }
}
