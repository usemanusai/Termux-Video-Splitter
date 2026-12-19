package dev.usemanusai.videosplitter.figma

import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt

enum class FrameMode {
    /** One frame per detected scene cut. */
    SCENE,

    /** One frame every N seconds. */
    INTERVAL,
}

data class VideoInfo(val durationMs: Long, val width: Int, val height: Int) {
    val aspectRatio: Double get() = if (width <= 0 || height <= 0) 16.0 / 9.0 else width.toDouble() / height.toDouble()
    val longEdgePx: Int get() = max(width, height)
    val isValid: Boolean get() = durationMs > 0 && width > 0 && height > 0
}

/**
 * The frame plan the user controls: which frames to take, how many, and at what
 * quality. Mirrors the video-to-figma panel's mode / count / interval / quality
 * controls.
 */
data class PlanSettings(
    val mode: FrameMode = FrameMode.SCENE,
    val maxFrames: Int = DEFAULT_MAX_FRAMES,
    val intervalMs: Long = DEFAULT_INTERVAL_MS,
    val longEdgePx: Int = DEFAULT_LONG_EDGE_PX,
) {
    companion object {
        const val DEFAULT_MAX_FRAMES = 12
        const val DEFAULT_INTERVAL_MS = 1_000L
        const val DEFAULT_LONG_EDGE_PX = 1920
        /** Same ceiling the Figma plugin's quality picker offers. */
        val QUALITY_STEPS = listOf(720, 1080, 1440, 1920, 2160)
    }
}

data class FramePlan(val timestampsMs: List<Long>, val settings: PlanSettings)

/**
 * Turns scene cuts or an interval into the concrete list of frame times to
 * extract, capped by the frame budget the plan allows.
 */
object FramePlanner {

    fun plan(info: VideoInfo, cutTimesMs: List<Long>, settings: PlanSettings): FramePlan {
        val times = when (settings.mode) {
            FrameMode.SCENE -> sceneTimes(cutTimesMs, info.durationMs, settings.maxFrames)
            FrameMode.INTERVAL -> intervalTimes(info.durationMs, settings.intervalMs, settings.maxFrames)
        }
        return FramePlan(times, settings)
    }

    /**
     * Scene-cut times inside the video, thinned evenly when there are more cuts
     * than the frame budget allows. The first and the last cut always survive,
     * so a thinned plan still spans the whole video.
     */
    fun sceneTimes(cutTimesMs: List<Long>, durationMs: Long, maxFrames: Int): List<Long> {
        val budget = max(1, maxFrames)
        val usable = cutTimesMs
            .filter { it >= 0 && (durationMs <= 0 || it <= durationMs) }
            .distinct()
            .sorted()
        if (usable.size <= budget) return usable
        if (budget == 1) return listOf(usable.first())
        val picked = ArrayList<Long>(budget)
        for (index in 0 until budget) {
            val source = (index.toDouble() * (usable.size - 1) / (budget - 1)).roundToInt()
            picked += usable[source.coerceIn(0, usable.lastIndex)]
        }
        return picked.distinct()
    }

    /**
     * Evenly spaced frame times, centred inside each interval so the opening
     * (usually still fading in) and the final black frame are not what gets
     * kept. When the interval would produce more frames than the budget, the
     * spacing widens to spread the budget across the whole video.
     */
    fun intervalTimes(durationMs: Long, intervalMs: Long, maxFrames: Int): List<Long> {
        if (durationMs <= 0) return emptyList()
        val budget = max(1, maxFrames)
        val requested = max(1L, intervalMs)
        val naive = ((durationMs + requested - 1) / requested).toInt().coerceAtLeast(1)
        if (naive <= budget) {
            val times = ArrayList<Long>(naive)
            var t = requested / 2
            while (t < durationMs) {
                times += t
                t += requested
            }
            if (times.isEmpty()) times += durationMs / 2
            return times
        }
        val spacing = durationMs.toDouble() / budget
        return List(budget) { index -> (((index + 0.5) * spacing).toLong()).coerceIn(0, durationMs - 1) }
    }

    /**
     * Long edge to export at: the quality the user picked, capped at the
     * video's own resolution. Re-encoding a 720p clip at 1920 only adds pixels,
     * never detail — video-to-figma does not upscale either.
     */
    fun exportLongEdge(info: VideoInfo, requestedLongEdgePx: Int): Int {
        val native = info.longEdgePx
        val requested = if (requestedLongEdgePx <= 0) PlanSettings.DEFAULT_LONG_EDGE_PX else requestedLongEdgePx
        if (native <= 0) return requested
        return min(native, requested)
    }

    /** Nearest quality step offered by the panel, for showing a suggestion. */
    fun qualityStep(settings: PlanSettings, info: VideoInfo): Int {
        val target = exportLongEdge(info, settings.longEdgePx)
        return PlanSettings.QUALITY_STEPS.minByOrNull { kotlin.math.abs(it - target) } ?: target
    }

    /**
     * The plan the panel proposes after analysing a video: scene cuts when the
     * video has a workable number of them, an interval otherwise.
     */
    fun suggestion(info: VideoInfo, cutCount: Int): PlanSettings {
        val mode = if (cutCount in 2..MAX_SUGGESTED_SCENE_FRAMES) FrameMode.SCENE else FrameMode.INTERVAL
        val count = when {
            mode == FrameMode.SCENE -> cutCount.coerceIn(1, 40)
            else -> 12
        }
        val interval = if (mode == FrameMode.INTERVAL && info.durationMs > 0) {
            val chunk = info.durationMs / 12.0
            max(500L, (chunk / 100).roundToInt() * 100L)
        } else {
            PlanSettings.DEFAULT_INTERVAL_MS
        }
        return PlanSettings(
            mode = mode,
            maxFrames = count,
            intervalMs = interval,
            longEdgePx = exportLongEdge(info, PlanSettings.DEFAULT_LONG_EDGE_PX),
        )
    }

    private const val MAX_SUGGESTED_SCENE_FRAMES = 60
}

/** Seconds with one decimal, the way the video-to-figma panel labels durations. */
fun formatSeconds(ms: Long): String {
    val seconds = ms / 1000.0
    val whole = seconds.toLong()
    val tenths = ((seconds - whole) * 10).roundToInt()
    return if (tenths == 0) "${whole}s" else "$whole.${tenths}s"
}
