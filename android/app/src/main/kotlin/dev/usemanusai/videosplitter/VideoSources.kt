package dev.usemanusai.videosplitter

import android.content.Context
import android.graphics.Bitmap
import android.media.MediaMetadataRetriever
import android.net.Uri
import android.provider.OpenableColumns
import dev.usemanusai.videosplitter.figma.BackendAnalysis
import dev.usemanusai.videosplitter.figma.BackendProtocol
import dev.usemanusai.videosplitter.figma.FrameSignature
import dev.usemanusai.videosplitter.figma.StripManifest
import dev.usemanusai.videosplitter.figma.VideoInfo
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL

/** A video the frames tab can work with, plus the identity used for duplicate checks. */
data class VideoProbe(
    val info: VideoInfo,
    val label: String,
    val fingerprint: String,
    val localFile: File? = null,
)

/**
 * Reads video metadata and turns frames into the small luminance signatures the
 * scene-cut detector compares.
 */
object VideoSampling {

    private const val SIGNATURE_WIDTH = 64

    /** Metadata for a document the user picked, opened through its content URI. */
    fun probeUri(context: Context, uri: Uri): VideoProbe {
        val name = displayName(context, uri) ?: "video"
        val size = displaySize(context, uri)
        val info = withRetriever { it.setDataSource(context, uri); infoOf(it) }
            ?: throw IllegalArgumentException("That file is not a decodable video")
        return VideoProbe(info, name, StripManifest.fingerprintOfFile(name, size, info.durationMs))
    }

    /** Metadata for a file already on the device (a download, or a picked file's cache copy). */
    fun probeFile(file: File): VideoProbe {
        val info = withRetriever { it.setDataSource(file.absolutePath); infoOf(it) }
            ?: throw IllegalArgumentException("That file is not a decodable video")
        return VideoProbe(
            info = info,
            label = file.name,
            fingerprint = StripManifest.fingerprintOfFile(file.name, file.length(), info.durationMs),
            localFile = file,
        )
    }

    /** Frame at [tMs], scaled so its long edge is at most [longEdgePx] (never upscaled). */
    fun frameAt(retriever: MediaMetadataRetriever, tMs: Long, longEdgePx: Int): Bitmap? {
        val raw = retriever.getFrameAtTime(tMs * 1000, MediaMetadataRetriever.OPTION_CLOSEST)
            ?: retriever.getFrameAtTime(tMs * 1000, MediaMetadataRetriever.OPTION_CLOSEST_SYNC)
            ?: return null
        return scaleToLongEdge(raw, longEdgePx).also { if (it !== raw) raw.recycle() }
    }

    fun scaleToLongEdge(bitmap: Bitmap, longEdgePx: Int): Bitmap {
        val longEdge = maxOf(bitmap.width, bitmap.height)
        if (longEdge <= 0 || longEdgePx <= 0 || longEdge <= longEdgePx) return bitmap
        val scale = longEdgePx.toDouble() / longEdge
        val width = (bitmap.width * scale).toInt().coerceAtLeast(1)
        val height = (bitmap.height * scale).toInt().coerceAtLeast(1)
        return Bitmap.createScaledBitmap(bitmap, width, height, true)
    }

    /** Downscaled luminance signature for cut detection. */
    fun signature(bitmap: Bitmap): FrameSignature {
        val targetWidth = SIGNATURE_WIDTH
        val targetHeight = (bitmap.height.toDouble() * targetWidth / bitmap.width).toInt().coerceAtLeast(8)
        val small = Bitmap.createScaledBitmap(bitmap, targetWidth, targetHeight, true)
        val pixels = IntArray(targetWidth * targetHeight)
        small.getPixels(pixels, 0, targetWidth, 0, 0, targetWidth, targetHeight)
        val gray = IntArray(pixels.size) { index ->
            val p = pixels[index]
            ((p shr 16 and 0xFF) * 299 + (p shr 8 and 0xFF) * 587 + (p and 0xFF) * 114) / 1000
        }
        if (small !== bitmap) small.recycle()
        return FrameSignature(targetWidth, targetHeight, gray)
    }

    fun <T> withRetriever(block: (MediaMetadataRetriever) -> T): T {
        val retriever = MediaMetadataRetriever()
        return try {
            block(retriever)
        } finally {
            try {
                retriever.release()
            } catch (_: Throwable) {
            }
        }
    }

    fun infoOf(retriever: MediaMetadataRetriever): VideoInfo? {
        val duration = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION)?.toLongOrNull() ?: 0
        var width = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_WIDTH)?.toIntOrNull() ?: 0
        var height = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_HEIGHT)?.toIntOrNull() ?: 0
        val rotation = retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_ROTATION)?.toIntOrNull() ?: 0
        if (rotation % 180 != 0) {
            val swap = width
            width = height
            height = swap
        }
        if (duration <= 0 || width <= 0 || height <= 0) return null
        return VideoInfo(duration, width, height)
    }

    private fun displayName(context: Context, uri: Uri): String? =
        context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { cursor ->
            if (cursor.moveToFirst()) cursor.getString(0) else null
        }

    private fun displaySize(context: Context, uri: Uri): Long =
        context.contentResolver.query(uri, arrayOf(OpenableColumns.SIZE), null, null, null)?.use { cursor ->
            if (cursor.moveToFirst() && !cursor.isNull(0)) cursor.getLong(0) else 0L
        } ?: 0L
}

/**
 * Downloads a link the phone can fetch directly (an MP4/WebM URL or a direct
 * media file). Site pages — YouTube, X, Vimeo — need the video-to-figma backend,
 * because resolving them takes yt-dlp, which cannot run on the phone.
 */
object LinkDownloader {

    private const val MAX_BYTES = 2L * 1024 * 1024 * 1024

    fun download(
        url: String,
        target: File,
        isCancelled: () -> Boolean = { false },
        onProgress: (Long, Long) -> Unit = { _, _ -> },
    ) {
        var current = URL(url)
        for (hop in 0..4) {
            if (isCancelled()) throw DownloadCancelled()
            val connection = (current.openConnection() as HttpURLConnection).apply {
                connectTimeout = 20_000
                readTimeout = 30_000
                instanceFollowRedirects = false
                setRequestProperty("User-Agent", "ScreenTimeline/1.5 (Android)")
            }
            try {
                val code = connection.responseCode
                if (code in 300..399) {
                    val location = connection.getHeaderField("Location")
                        ?: throw IllegalStateException("The link redirected without a target")
                    current = URL(URL(current, location).toString())
                    continue
                }
                if (code !in 200..299) {
                    val detail = connection.errorStream?.bufferedReader()?.use { it.readText().take(200) }.orEmpty()
                    throw IllegalStateException("Download failed with HTTP $code${if (detail.isBlank()) "" else ": $detail"}")
                }
                val length = connection.contentLengthLong.takeIf { it > 0 } ?: -1L
                if (length > MAX_BYTES) throw IllegalStateException("That link is larger than 2 GB")
                target.parentFile?.mkdirs()
                var copied = 0L
                connection.inputStream.use { input ->
                    FileOutputStream(target).use { output ->
                        val buffer = ByteArray(64 * 1024)
                        while (true) {
                            if (isCancelled()) throw DownloadCancelled()
                            val read = input.read(buffer)
                            if (read < 0) break
                            output.write(buffer, 0, read)
                            copied += read
                            if (copied > MAX_BYTES) throw IllegalStateException("That download is larger than 2 GB")
                            onProgress(copied, length)
                        }
                    }
                }
                return
            } finally {
                connection.disconnect()
            }
        }
        throw IllegalStateException("The link redirected too many times")
    }

    fun isProbablyMedia(url: String): Boolean {
        val path = url.substringBefore('#').substringBefore('?').lowercase()
        return MEDIA_EXTENSIONS.any { path.endsWith(it) }
    }

    private val MEDIA_EXTENSIONS = listOf(".mp4", ".m4v", ".mov", ".webm", ".mkv", ".3gp", ".avi")
}

/**
 * Client for the video-to-figma backend (`/analyze` and `/extract`) over the
 * local network. This is what makes YouTube/X/Vimeo links work: the backend
 * owns yt-dlp and ffmpeg, the phone owns the UI and the filmstrip.
 */
object BackendClient {

    fun analyze(baseUrl: String, url: String): BackendAnalysis {
        val body = post(BackendProtocol.endpoint(baseUrl, BackendProtocol.ANALYZE_PATH), BackendProtocol.analyzeRequest(url))
        return BackendProtocol.parseAnalysis(body)
    }

    fun extract(baseUrl: String, request: String): List<String> {
        val body = post(BackendProtocol.endpoint(baseUrl, BackendProtocol.EXTRACT_PATH), request)
        return BackendProtocol.parseFrameUrls(body)
    }

    fun downloadFrame(url: String, target: File) {
        val connection = (URL(url).openConnection() as HttpURLConnection).apply {
            connectTimeout = 15_000
            readTimeout = 30_000
            instanceFollowRedirects = true
            setRequestProperty("User-Agent", "ScreenTimeline/1.5 (Android)")
        }
        try {
            if (connection.responseCode !in 200..299) {
                throw IllegalStateException("Frame download failed with HTTP ${connection.responseCode}")
            }
            target.parentFile?.mkdirs()
            connection.inputStream.use { input -> FileOutputStream(target).use { input.copyTo(it) } }
        } finally {
            connection.disconnect()
        }
    }

    private fun post(endpoint: String, body: String): String {
        val connection = (URL(endpoint).openConnection() as HttpURLConnection).apply {
            requestMethod = "POST"
            connectTimeout = 15_000
            readTimeout = 180_000
            doOutput = true
            setRequestProperty("Content-Type", "application/json")
            setRequestProperty("User-Agent", "ScreenTimeline/1.5 (Android)")
        }
        try {
            connection.outputStream.use { it.write(body.toByteArray()) }
            val code = connection.responseCode
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() }.orEmpty()
            if (code !in 200..299) {
                throw IllegalStateException("The backend answered HTTP $code${if (text.isBlank()) "" else ": ${text.take(200)}"}")
            }
            return text
        } finally {
            connection.disconnect()
        }
    }
}
