package dev.usemanusai.videosplitter.figma

import kotlin.math.roundToInt

/**
 * Geometry of one horizontal filmstrip: frames laid out left to right at the
 * video's native aspect ratio, separated by a fixed gap — the same shape the
 * video-to-figma plugin builds as an auto-layout row in Figma.
 */
data class StripLayout(
    val frameCount: Int,
    val frameWidthPx: Int,
    val frameHeightPx: Int,
    val gapPx: Int,
) {
    val stackWidthPx: Int
        get() = if (frameCount <= 0) 0 else frameCount * frameWidthPx + (frameCount - 1) * gapPx

    val stackHeightPx: Int get() = if (frameCount <= 0) 0 else frameHeightPx

    val aspectRatio: Double
        get() = if (frameHeightPx <= 0) 16.0 / 9.0 else frameWidthPx.toDouble() / frameHeightPx
}

object StripGeometry {
    const val DEFAULT_GAP_PX = 24

    /** Frame size for [frameCount] frames exported at [longEdgePx] on the long edge. */
    fun layout(
        info: VideoInfo,
        longEdgePx: Int,
        frameCount: Int,
        gapPx: Int = DEFAULT_GAP_PX,
    ): StripLayout {
        val targetLongEdge = FramePlanner.exportLongEdge(info, longEdgePx)
        val sourceLongEdge = info.longEdgePx
        val scale = if (sourceLongEdge > 0) {
            (targetLongEdge.toDouble() / sourceLongEdge).coerceAtMost(1.0)
        } else {
            1.0
        }
        val width = if (info.width > 0) (info.width * scale).roundToInt().coerceAtLeast(1) else targetLongEdge
        val height = if (info.height > 0) (info.height * scale).roundToInt().coerceAtLeast(1) else (targetLongEdge * 9 / 16).coerceAtLeast(1)
        return StripLayout(
            frameCount = frameCount.coerceAtLeast(0),
            frameWidthPx = width,
            frameHeightPx = height,
            gapPx = gapPx.coerceAtLeast(0),
        )
    }
}
