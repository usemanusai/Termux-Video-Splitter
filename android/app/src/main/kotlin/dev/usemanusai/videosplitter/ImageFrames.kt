package dev.usemanusai.videosplitter

import android.graphics.Bitmap
import android.media.Image
import java.nio.ByteBuffer

/**
 * Converts captured RGBA images into bitmaps, handling row padding, with one
 * reusable packed buffer per producer.
 */
object ImageFrames {
    class Packed {
        internal var buffer: ByteBuffer? = null

        fun obtain(size: Int): ByteBuffer {
            val existing = buffer
            return if (existing != null && existing.capacity() >= size) {
                existing.clear().limit(size) as ByteBuffer
            } else {
                ByteBuffer.allocateDirect(size).also { buffer = it }
            }
        }
    }

    fun toBitmap(image: Image, packed: Packed): Bitmap {
        val plane = image.planes[0]
        val buffer = plane.buffer
        val pixelStride = plane.pixelStride
        val rowStride = plane.rowStride
        val width = image.width
        val height = image.height
        val packedSize = width * height * pixelStride
        val out = packed.obtain(packedSize)
        if (rowStride == width * pixelStride) {
            buffer.clear()
            buffer.limit(minOf(buffer.capacity(), packedSize))
            out.put(buffer)
        } else {
            for (row in 0 until height) {
                buffer.limit(row * rowStride + width * pixelStride)
                buffer.position(row * rowStride)
                out.put(buffer)
            }
        }
        out.flip()
        val bitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
        bitmap.copyPixelsFromBuffer(out)
        return bitmap
    }
}
