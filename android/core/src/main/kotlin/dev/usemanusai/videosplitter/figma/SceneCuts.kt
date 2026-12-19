package dev.usemanusai.videosplitter.figma

import kotlin.math.abs

/**
 * Downscaled luminance signature of one video frame.
 *
 * Samples are deliberately tiny (a few hundred pixels) — the cut detector only
 * cares about how much the picture changed, not about the picture itself.
 */
class FrameSignature(val width: Int, val height: Int, val pixels: IntArray) {

    /** Mean absolute luminance difference from [other], normalised to 0..1. */
    fun meanAbsDiff(other: FrameSignature): Double {
        val n = pixels.size
        if (n == 0 || other.pixels.size != n) return 1.0
        var total = 0L
        for (index in 0 until n) total += abs(pixels[index] - other.pixels[index])
        return total.toDouble() / (n * 255.0)
    }
}

data class CutConfig(
    /** Mean absolute luminance difference that counts as a scene change. */
    val threshold: Double = 0.18,
    /** Cuts closer together than this are treated as one. */
    val minGapMs: Long = 350,
    /** Whether the opening frame of the video counts as a cut. */
    val keepFirstFrame: Boolean = true,
)

/**
 * On-device stand-in for the video-to-figma backend's PySceneDetect pass.
 *
 * It compares each sampled frame with the one before it and records a cut where
 * the picture changed enough to be a new scene rather than motion. Pure Kotlin,
 * fed entirely by timestamps, so it is unit-testable on the JVM and behaves the
 * same on a phone.
 */
class SceneCutDetector(private val config: CutConfig = CutConfig()) {

    private var previous: FrameSignature? = null
    private var sawFirst = false
    private var lastCutMs: Long? = null
    private val recorded = ArrayList<Long>()

    /** Feeds one sampled frame in; returns the cut time when this frame starts a new scene. */
    fun onSample(tMs: Long, signature: FrameSignature, score: Double? = null): Long? {
        val diff = score ?: previous?.let { signature.meanAbsDiff(it) } ?: 1.0
        val first = !sawFirst
        sawFirst = true
        previous = signature
        if (first) {
            if (!config.keepFirstFrame) return null
            recorded += tMs
            lastCutMs = tMs
            return tMs
        }
        if (diff < config.threshold) return null
        val last = lastCutMs
        if (last != null && tMs - last < config.minGapMs) return null
        recorded += tMs
        lastCutMs = tMs
        return tMs
    }

    val cuts: List<Long> get() = recorded.toList()
}
