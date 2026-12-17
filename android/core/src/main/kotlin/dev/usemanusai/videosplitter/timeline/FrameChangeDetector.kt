package dev.usemanusai.videosplitter.timeline

/**
 * Change detector for a live stream of screen frames.
 *
 * This is the Kotlin port of the semantics the Termux recorder uses: a
 * screenshot is kept only when the screen changed and settled, one sample is
 * kept per burst interval while the screen keeps changing, a return to an
 * already stored screen reuses that screenshot, and a short-lived deviation
 * from the previous screen (a notification banner, an accidental detour) is
 * removed as a transient.
 *
 * The detector is pure Kotlin and driven entirely by the timestamps carried
 * on the frames it sees, so it is unit-testable on the JVM and behaves the
 * same on-device.
 */
class FrameChangeDetector(
    private val config: DetectionConfig = DetectionConfig(),
) {
    /** Downscaled grayscale signature of a frame. */
    class Signature(val width: Int, val height: Int, val pixels: IntArray) {
        /** Fraction of sampled pixels that differ by more than [threshold] levels. */
        fun diffRatio(other: Signature, threshold: Int = 24): Double {
            val n = width * height
            if (n == 0 || other.width * other.height != n) return 1.0
            var changed = 0
            for (i in 0 until n) {
                if (kotlin.math.abs(pixels[i] - other.pixels[i]) > threshold) changed++
            }
            return changed.toDouble() / n
        }
    }

    sealed class Decision {
        /** The frame changed the screen and the screen is still changing. */
        data class Sample(val tMs: Long) : Decision()

        /** The screen changed and has now stood still for [stillMs]; store a state. */
        data class State(val tMs: Long, val stillMs: Long) : Decision()

        /** The screen came back to an already stored frame. */
        data class Return(val tMs: Long, val sameAsFrameId: String, val awayMs: Long) : Decision()

        /** Nothing worth storing: the change was too small or too regular. */
        data class Noise(val tMs: Long) : Decision()
    }

    data class StoredFrame(
        val frameId: String,
        val tMs: Long,
        val frameClass: String,
        val signature: Signature,
    )

    private var nextId = 1
    private val anchors = ArrayDeque<StoredFrame>()
    private var lastSeen: Signature? = null
    private var lastSeenTMs = 0L
    private var lastChangeTMs = 0L
    private var excursionStartTMs = 0L
    private var stillSinceTMs = 0L
    private var changing = false
    private var lastSampleTMs = 0L

    /** The frame whose screen is showing right now (settled screens only). */
    private var currentScreen: String? = null

    /** When each stored anchor was actually left by a change. */
    private val departures = HashMap<String, Long>()

    /** Frame ids stored so far, oldest first. */
    val stored: List<StoredFrame> get() = anchors.toList()

    /**
     * Feed one captured frame in. Returns what should happen with it. Only the
     * returned [Decision.State] and [Decision.Sample] frames are meant to be
     * written to disk; a state that turns out to be a transient is retracted
     * by [retractTransient].
     */
    fun onFrame(tMs: Long, signature: Signature): Decision {
        val last = lastSeen
        lastSeen = signature
        if (last == null) {
            lastChangeTMs = tMs
            lastSeenTMs = tMs
            lastSampleTMs = tMs
            changing = false
            return store(tMs, "state")
        }
        val diff = signature.diffRatio(last)
        lastSeenTMs = tMs
        if (diff < config.noiseRatio) {
            // The screen is effectively still.
            if (changing) {
                // A change was in progress: only settle once the screen has
                // stood still for the configured settling interval.
                if (stillSinceTMs == 0L) stillSinceTMs = tMs
                if (tMs - stillSinceTMs < config.settleMs) return Decision.Noise(tMs)
                // A change was in progress and has now settled: keep a state,
                // unless the settled screen is one we already had before the
                // excursion began, which makes it a return instead.
                changing = false
                val match = matchAnchor(signature)
                if (match != null && match.tMs <= excursionStartTMs) {
                    return Decision.Return(tMs, match.frameId, awayMs = tMs - departureMs(match.frameId))
                }
                return store(tMs, "state", stillMs = tMs - stillSinceTMs)
            }
            return Decision.Noise(tMs)
        }
        if (diff < config.contentRatio) {
            // Below the content threshold: regular noise such as a blinking
            // cursor. Do not treat this as a change, but refresh the baseline
            // so a slow real change cannot accumulate unseen.
            return Decision.Noise(tMs)
        }
        // The screen genuinely changed. If it now matches a screen we already
        // stored, this is a return to that screen, not new content.
        matchAnchor(signature)?.let { anchor ->
            val awayMs = tMs - departureMs(anchor.frameId)
            changing = false
            currentScreen = anchor.frameId
            return Decision.Return(tMs, anchor.frameId, awayMs = awayMs)
        }
        if (!changing) {
            changing = true
            excursionStartTMs = tMs
            // The screen actually being left is the current settled screen,
            // which after a return is not necessarily the newest anchor.
            currentScreen?.let { departures[it] = tMs }
        }
        // Stillness is measured from the last real change, so a resumed
        // change restarts the settling interval.
        stillSinceTMs = 0L
        lastChangeTMs = tMs
        if (tMs - excursionStartTMs >= config.burstIntervalMs && tMs - lastSampleTMs >= config.burstIntervalMs) {
            lastSampleTMs = tMs
            return store(tMs, "sample")
        }
        return Decision.Noise(tMs)
    }

    /**
     * Called after a [Decision.Return]: the frames stored during the excursion
     * away from the returned-to screen are transient if the excursion was
     * short (a notification banner, a mis-tap backed out of). Returns the
     * frame ids to drop, empty when the excursion lived long enough to keep.
     */
    fun retractTransient(returnedToFrameId: String, tMs: Long): List<String> {
        val anchor = anchors.firstOrNull { it.frameId == returnedToFrameId } ?: return emptyList()
        val excursion = anchors.filter { it.tMs > anchor.tMs }
        if (excursion.isEmpty()) return emptyList()
        return if (tMs - departureMs(returnedToFrameId) <= config.transientMaxMs) {
            anchors.removeAll(excursion)
            for (frame in excursion) departures.remove(frame.frameId)
            excursion.map { it.frameId }
        } else {
            emptyList()
        }
    }

    /** When the screen actually left [frameId], as far as this detector knows. */
    private fun departureMs(frameId: String): Long =
        departures[frameId]
            // No departure was observed for this frame in the current window;
            // the stored timestamp is the honest fallback.
            ?: anchors.firstOrNull { it.frameId == frameId }?.tMs
            ?: 0L

    private fun store(tMs: Long, frameClass: String, stillMs: Long = 0): Decision {
        val signature = lastSeen ?: return Decision.Noise(tMs)
        val frameId = "f%06d".format(nextId++)
        val frame = StoredFrame(frameId, tMs, frameClass, signature)
        anchors.addLast(frame)
        if (frameClass == "state") currentScreen = frameId
        while (anchors.size > config.anchorWindow) {
            val evicted = anchors.removeFirst()
            departures.remove(evicted.frameId)
        }
        departures.keys.retainAll(anchors.map { it.frameId }.toSet())
        return if (frameClass == "state") Decision.State(tMs, stillMs) else Decision.Sample(tMs)
    }

    private fun matchAnchor(signature: Signature): StoredFrame? =
        anchors.lastOrNull { it.signature.diffRatio(signature) < config.returnRatio }
}

data class DetectionConfig(
    /** Fraction of sampled pixels that must differ for the frame to count as changed. */
    val contentRatio: Double = 0.004,
    /** Changes below this fraction are regular noise (cursor blink, timer). */
    val noiseRatio: Double = 0.0008,
    /** Diff ratio below which a frame counts as the same screen as an anchor. */
    val returnRatio: Double = 0.002,
    /** An excursion away from a screen shorter than this is a transient. */
    val transientMaxMs: Long = 4_000,
    /** How long the screen must stand still before a state is kept. */
    val settleMs: Long = 400,
    /** While the screen keeps changing, one sample per this interval. */
    val burstIntervalMs: Long = 1000,
    /** How many recent frames stay in the anchor window for return matching. */
    val anchorWindow: Int = 12,
    /** Fraction of the top of the screen ignored (status bar strip). */
    val ignoreTopFraction: Double = 0.04,
)
