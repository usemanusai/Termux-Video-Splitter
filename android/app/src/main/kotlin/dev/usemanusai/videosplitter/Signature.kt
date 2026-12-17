package dev.usemanusai.videosplitter

import android.graphics.Bitmap

/**
 * Converts a captured frame into the downscaled grayscale signature the
 * change detector compares. The top strip (status bar) is ignored, matching
 * the Termux recorder's ignored-region behaviour.
 */
object Signature {
    fun from(bitmap: Bitmap, ignoreTopFraction: Double = 0.04): dev.usemanusai.videosplitter.timeline.FrameChangeDetector.Signature {
        val targetWidth = 96
        val sourceTop = (bitmap.height * ignoreTopFraction).toInt()
        val sourceHeight = bitmap.height - sourceTop
        val targetHeight = (sourceHeight * targetWidth / bitmap.width).coerceAtLeast(8)
        val strip = Bitmap.createBitmap(bitmap, 0, sourceTop, bitmap.width, sourceHeight)
        val small = Bitmap.createScaledBitmap(strip, targetWidth, targetHeight, true)
        val pixels = IntArray(targetWidth * targetHeight)
        small.getPixels(pixels, 0, targetWidth, 0, 0, targetWidth, targetHeight)
        val gray = IntArray(pixels.size) { i ->
            val p = pixels[i]
            ((p shr 16 and 0xFF) * 299 + (p shr 8 and 0xFF) * 587 + (p and 0xFF) * 114) / 1000
        }
        if (small !== strip) small.recycle()
        strip.recycle()
        return dev.usemanusai.videosplitter.timeline.FrameChangeDetector.Signature(targetWidth, targetHeight, gray)
    }
}
