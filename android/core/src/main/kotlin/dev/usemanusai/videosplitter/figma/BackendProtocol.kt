package dev.usemanusai.videosplitter.figma

import dev.usemanusai.videosplitter.recon.Json

/** What `/analyze` told us about a link. */
data class BackendAnalysis(
    val jobId: String?,
    val title: String?,
    val info: VideoInfo,
    val qualities: List<Int> = emptyList(),
    val sceneTimesMs: List<Long> = emptyList(),
    val suggestedFrames: Int? = null,
    val suggestedQualityHeight: Int? = null,
    val error: String? = null,
) {
    val ok: Boolean get() = error == null && jobId != null
}

/**
 * The request bodies and reply parsing for the video-to-figma backend
 * (`backend/` in MarkKnd/video-to-figma): `POST /analyze` and `POST /extract`.
 *
 * The replies are read tolerantly by key name — the backend is a local,
 * evolving service, and a field it renames should degrade a suggestion, not
 * break the export.
 */
object BackendProtocol {

    const val ANALYZE_PATH = "/analyze"
    const val EXTRACT_PATH = "/extract"

    fun endpoint(baseUrl: String, path: String): String {
        val trimmed = baseUrl.trim().trimEnd('/')
        return if (trimmed.contains("://")) trimmed + path else "http://$trimmed$path"
    }

    fun analyzeRequest(url: String): String = Json.encode(linkedMapOf("url" to url))

    fun extractRequest(
        jobId: String,
        mode: FrameMode,
        intervalMs: Long,
        longEdgePx: Int,
        maxFrames: Int,
    ): String = Json.encode(
        linkedMapOf(
            "job_id" to jobId,
            "mode" to if (mode == FrameMode.SCENE) "scene" else "interval",
            "interval_seconds" to intervalMs / 1000.0,
            "quality_height" to longEdgePx,
            "max_frames" to maxFrames,
        ),
    )

    fun parseAnalysis(body: String): BackendAnalysis {
        val root = MiniJson.parse(body).asJsonMap()
            ?: return BackendAnalysis(
                jobId = null, title = null, info = VideoInfo(0, 0, 0),
                error = "The backend's /analyze reply was not JSON",
            )
        val failure = valueFor(root, "error", "detail", "message").asJsonString()
        val jobId = valueFor(root, "job_id", "jobId", "id").asJsonString()
        val durationMs = durationMsOf(root)
        val width = valueFor(root, "width", "video_width", "w").asJsonInt() ?: 0
        val height = valueFor(root, "height", "video_height", "h").asJsonInt() ?: 0
        val qualities = (valueFor(root, "qualities", "formats").asJsonList())
            ?.mapNotNull { it.asJsonInt() ?: it.asJsonMap()?.get("height").asJsonInt() }
            ?.distinct()
            ?.sortedDescending()
            ?: emptyList()
        val scenes = sceneTimes(root)
        val suggested = valueFor(root, "suggested_frames", "suggested_count", "frame_count", "suggested").asJsonInt()
            ?: (valueFor(root, "suggestions").asJsonMap())?.get("frames").asJsonInt()
        val quality = valueFor(root, "suggested_quality", "suggested_height", "quality_height").asJsonInt()
            ?: (valueFor(root, "suggestions").asJsonMap())?.get("quality").asJsonInt()
        val title = valueFor(root, "title", "name", "video_title").asJsonString()
        return BackendAnalysis(
            jobId = jobId,
            title = title,
            info = VideoInfo(durationMs, width, height),
            qualities = qualities,
            sceneTimesMs = scenes,
            suggestedFrames = suggested,
            suggestedQualityHeight = quality,
            error = if (jobId == null && failure == null) "The backend's reply carried no job_id" else failure,
        )
    }

    /** Every http(s) frame URL in an `/extract` reply, in reply order. */
    fun parseFrameUrls(body: String): List<String> {
        val root = MiniJson.parse(body) ?: return emptyList()
        val urls = ArrayList<String>()
        collectUrls(root, urls)
        return urls.distinct()
    }

    private fun collectUrls(value: Any?, out: MutableList<String>) {
        when (value) {
            is String -> if (value.startsWith("http://") || value.startsWith("https://")) out += value
            is Map<*, *> -> value.values.forEach { collectUrls(it, out) }
            is List<*> -> value.forEach { collectUrls(it, out) }
        }
    }

    private fun durationMsOf(root: Map<String, Any?>): Long {
        valueFor(root, "duration_ms", "durationMs").asJsonLong()?.let { return it }
        val seconds = valueFor(root, "duration", "duration_s", "duration_seconds").asJsonDouble()
        return if (seconds != null) (seconds * 1000).toLong() else 0
    }

    private fun sceneTimes(root: Map<String, Any?>): List<Long> {
        val direct = valueFor(root, "scene_times", "sceneTimes", "scenes", "cuts")
        val list = direct.asJsonList() ?: return emptyList()
        val out = ArrayList<Long>()
        for (entry in list) {
            val map = entry.asJsonMap()
            val seconds = if (map != null) {
                valueFor(map, "time", "t", "seconds", "at").asJsonDouble()
            } else {
                entry.asJsonDouble()
            } ?: continue
            out += (seconds * 1000).toLong()
        }
        return out.sorted()
    }

    /** First of [names] present anywhere in [root], depth-first. */
    private fun valueFor(root: Map<String, Any?>, vararg names: String): Any? {
        for (name in names) root[name]?.let { return it }
        for (value in root.values) {
            val nested = value.asJsonMap() ?: continue
            val found = valueFor(nested, *names)
            if (found != null) return found
        }
        return null
    }
}
