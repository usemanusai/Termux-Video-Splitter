package dev.usemanusai.videosplitter

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.media.MediaMetadataRetriever
import android.net.Uri
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import dev.usemanusai.videosplitter.figma.BackendProtocol
import dev.usemanusai.videosplitter.figma.FrameMode
import dev.usemanusai.videosplitter.figma.FramePlan
import dev.usemanusai.videosplitter.figma.FramePlanner
import dev.usemanusai.videosplitter.figma.PlanSettings
import dev.usemanusai.videosplitter.figma.SceneCutDetector
import dev.usemanusai.videosplitter.figma.StripFrame
import dev.usemanusai.videosplitter.figma.StripGeometry
import dev.usemanusai.videosplitter.figma.StripJob
import dev.usemanusai.videosplitter.figma.StripManifest
import dev.usemanusai.videosplitter.figma.StripSource
import dev.usemanusai.videosplitter.figma.VideoInfo
import java.io.File
import java.io.FileOutputStream
import java.util.concurrent.atomic.AtomicBoolean

/**
 * The frames tab's background work: analyse a video into scene cuts, then
 * export the planned frames as one horizontal filmstrip.
 *
 * Two sources, and for each the same seven steps the video-to-figma tool
 * documents — link, analyse, settings, destination page, editable output,
 * aspect-correct horizontal stack, duplicate check:
 *  - a video on the phone (or a link the phone can download itself): analysed
 *    and extracted entirely on-device, no server involved;
 *  - a link the phone cannot resolve (YouTube, X, Vimeo): handed to a
 *    video-to-figma backend on the local network, which owns yt-dlp and
 *    ffmpeg.
 */
/** Thrown when the user cancels a direct link download mid-stream. */
class DownloadCancelled : Exception("download cancelled")

class FramesService : Service() {

    private val busy = AtomicBoolean(false)

    @Volatile
    private var cancelled = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_ANALYZE -> launch(intent, "Analyzing video") { analyze(it) }
            ACTION_EXPORT -> launch(intent, "Extracting frames") { export(it) }
            ACTION_STOP -> {
                cancelled = true
                if (!busy.get()) {
                    publishCancelled("Nothing is running")
                    stopSelf()
                }
            }
        }
        return START_NOT_STICKY
    }

    private fun launch(intent: Intent, title: String, body: (Intent) -> Unit) {
        startForegroundWith(title)
        if (!busy.compareAndSet(false, true)) {
            // The delivery still has to be answered with startForeground, but
            // the operation already running owns this service and its cleanup.
            status("An export is already running — cancel it or wait for it to finish")
            return
        }
        cancelled = false
        Thread {
            var failure: String? = null
            try {
                body(intent)
            } catch (t: Throwable) {
                failure = t.message ?: t.javaClass.simpleName
                status("Failed: $failure")
                sendBroadcast(Intent(ACTION_FAILED).setPackage(packageName).putExtra(EXTRA_ERROR, failure))
            } finally {
                busy.set(false)
                ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
                stopSelf()
            }
        }.start()
    }

    // ---- analyze ----------------------------------------------------------

    private fun analyze(intent: Intent) {
        val kind = intent.getStringExtra(EXTRA_SOURCE_KIND) ?: StripSource.KIND_FILE
        if (kind == StripSource.KIND_URL) {
            val url = intent.getStringExtra(EXTRA_URL)?.trim().orEmpty()
            if (url.isEmpty()) throw IllegalArgumentException("Paste a video link first")
            val backend = intent.getStringExtra(EXTRA_BACKEND_URL)?.trim().orEmpty()
            if (backend.isNotEmpty() && !LinkDownloader.isProbablyMedia(url)) {
                analyzeWithBackend(url, backend)
            } else {
                val file = try {
                    download(url)
                } catch (_: DownloadCancelled) {
                    publishCancelled("Analysis cancelled")
                    return
                }
                val probe = VideoSampling.probeFile(file)
                analyzeProbed(
                    probe.copy(label = url, fingerprint = StripManifest.fingerprintOfUrl(url)),
                    kind, localPath = file.absolutePath,
                ) { it.setDataSource(file.absolutePath) }
            }
        } else {
            @Suppress("DEPRECATION")
            val uri: Uri = intent.getParcelableExtra(EXTRA_URI)
                ?: throw IllegalArgumentException("Pick a video file first")
            val probe = VideoSampling.probeUri(this, uri)
            analyzeProbed(probe, kind, localPath = null) { it.setDataSource(this, uri) }
        }
    }

    private fun analyzeProbed(
        probe: VideoProbe,
        kind: String,
        localPath: String?,
        setup: (MediaMetadataRetriever) -> Unit,
    ) {
        val info = probe.info
        val step = analysisStepMs(info.durationMs)
        val detector = SceneCutDetector()
        status("Analyzing ${probe.label}…")
        VideoSampling.withRetriever { retriever ->
            setup(retriever)
            var t = 0L
            var samples = 0
            while (t < info.durationMs && !cancelled) {
                val frame = retriever.getFrameAtTime(t * 1000, MediaMetadataRetriever.OPTION_CLOSEST_SYNC)
                if (frame == null) break
                try {
                    detector.onSample(t, VideoSampling.signature(frame))
                } finally {
                    frame.recycle()
                }
                samples++
                if (samples % 10 == 0) status("Analyzing… $samples samples · ${detector.cuts.size} scene cuts")
                t += step
            }
        }
        if (cancelled) {
            publishCancelled("Analysis cancelled")
            return
        }
        val cuts = detector.cuts
        publishAnalyzed(
            probe = probe, kind = kind, cuts = cuts,
            suggestion = FramePlanner.suggestion(info, cuts.size),
            localPath = localPath, backendJobId = null, backendUrl = null,
        )
    }

    private fun analyzeWithBackend(url: String, backend: String) {
        if (cancelled) {
            publishCancelled("Analysis cancelled")
            return
        }
        status("Asking the backend at $backend…")
        val reply = BackendClient.analyze(backend, url)
        if (cancelled) {
            publishCancelled("Analysis cancelled")
            return
        }
        if (!reply.ok) {
            throw IllegalStateException(reply.error ?: "The backend could not analyze that link")
        }
        val info = reply.info
        if (!info.isValid) throw IllegalStateException("The backend returned no video metadata")
        val base = FramePlanner.suggestion(info, reply.sceneTimesMs.size)
        val suggestion = PlanSettings(
            mode = if (reply.sceneTimesMs.size >= 2) FrameMode.SCENE else base.mode,
            maxFrames = reply.suggestedFrames?.coerceIn(1, 200) ?: base.maxFrames,
            intervalMs = base.intervalMs,
            longEdgePx = reply.suggestedQualityHeight?.takeIf { it > 0 } ?: base.longEdgePx,
        )
        publishAnalyzed(
            probe = VideoProbe(
                info = info,
                label = reply.title ?: url,
                fingerprint = StripManifest.fingerprintOfUrl(url),
            ),
            kind = StripSource.KIND_BACKEND,
            cuts = reply.sceneTimesMs,
            suggestion = suggestion,
            localPath = null,
            backendJobId = reply.jobId,
            backendUrl = backend,
        )
    }

    private fun analysisStepMs(durationMs: Long): Long {
        if (durationMs <= 0) return 500L
        val even = durationMs / ANALYSIS_SAMPLES
        return even.coerceIn(250L, 8_000L)
    }

    private fun publishAnalyzed(
        probe: VideoProbe,
        kind: String,
        cuts: List<Long>,
        suggestion: PlanSettings,
        localPath: String?,
        backendJobId: String?,
        backendUrl: String?,
    ) {
        val info = probe.info
        status(
            "Analyzed ${probe.label}: ${info.width}×${info.height}, " +
                "${cuts.size} scene cuts — suggested ${suggestion.maxFrames} frames",
        )
        sendBroadcast(
            Intent(ACTION_ANALYZED).setPackage(packageName)
                .putExtra(EXTRA_SOURCE_KIND, kind)
                .putExtra(EXTRA_LABEL, probe.label)
                .putExtra(EXTRA_FINGERPRINT, probe.fingerprint)
                .putExtra(EXTRA_LOCAL_PATH, localPath)
                .putExtra(EXTRA_BACKEND_JOB_ID, backendJobId)
                .putExtra(EXTRA_BACKEND_URL, backendUrl)
                .putExtra(EXTRA_DURATION_MS, info.durationMs)
                .putExtra(EXTRA_WIDTH, info.width)
                .putExtra(EXTRA_HEIGHT, info.height)
                .putExtra(EXTRA_CUTS, cuts.toLongArray())
                .putExtra(EXTRA_MODE, suggestion.mode.name)
                .putExtra(EXTRA_MAX_FRAMES, suggestion.maxFrames)
                .putExtra(EXTRA_INTERVAL_MS, suggestion.intervalMs)
                .putExtra(EXTRA_LONG_EDGE, suggestion.longEdgePx),
        )
    }

    // ---- export -----------------------------------------------------------

    private fun export(intent: Intent) {
        val kind = intent.getStringExtra(EXTRA_SOURCE_KIND) ?: StripSource.KIND_FILE
        val label = intent.getStringExtra(EXTRA_LABEL).orEmpty()
        val fingerprint = intent.getStringExtra(EXTRA_FINGERPRINT).orEmpty()
        val page = intent.getStringExtra(EXTRA_PAGE).orEmpty()
        val backendJobId = intent.getStringExtra(EXTRA_BACKEND_JOB_ID)
        val backendUrl = intent.getStringExtra(EXTRA_BACKEND_URL).orEmpty().trim()
        val timestamps = intent.getLongArrayExtra(EXTRA_TIMESTAMPS)?.toList() ?: emptyList()
        val analyzedInfo = VideoInfo(
            durationMs = intent.getLongExtra(EXTRA_DURATION_MS, 0),
            width = intent.getIntExtra(EXTRA_WIDTH, 0),
            height = intent.getIntExtra(EXTRA_HEIGHT, 0),
        )
        val settings = PlanSettings(
            mode = runCatching { FrameMode.valueOf(intent.getStringExtra(EXTRA_MODE) ?: "") }
                .getOrDefault(FrameMode.SCENE),
            maxFrames = intent.getIntExtra(EXTRA_MAX_FRAMES, PlanSettings.DEFAULT_MAX_FRAMES),
            intervalMs = intent.getLongExtra(EXTRA_INTERVAL_MS, PlanSettings.DEFAULT_INTERVAL_MS),
            longEdgePx = intent.getIntExtra(EXTRA_LONG_EDGE, PlanSettings.DEFAULT_LONG_EDGE_PX),
        )

        val frames: List<StripFrame>
        val info: VideoInfo
        val resolvedKind: String
        if (kind == StripSource.KIND_BACKEND) {
            val jobId = backendJobId ?: throw IllegalStateException("Analyze that link again before exporting")
            if (backendUrl.isEmpty()) throw IllegalStateException("The backend address is missing")
            status("Extracting frames through the backend…")
            val urls = BackendClient.extract(
                backendUrl,
                BackendProtocol.extractRequest(jobId, settings.mode, settings.intervalMs, settings.longEdgePx, settings.maxFrames),
            )
            if (urls.isEmpty()) throw IllegalStateException("The backend returned no frames for that video")
            if (cancelled) {
                publishCancelled("Export cancelled")
                return
            }
            val jobDir = newJobDir(page)
            val framesDir = File(jobDir, "frames").apply { mkdirs() }
            val downloaded = ArrayList<StripFrame>()
            val targetLongEdge = FramePlanner.exportLongEdge(analyzedInfo, settings.longEdgePx)
            for (url in urls) {
                if (cancelled || downloaded.size >= settings.maxFrames.coerceAtLeast(1)) break
                val staged = File(framesDir, "frame-%04d.source".format(downloaded.size + 1))
                try {
                    BackendClient.downloadFrame(url, staged)
                    val source = BitmapFactory.decodeFile(staged.absolutePath) ?: continue
                    val scaled = VideoSampling.scaleToLongEdge(source, targetLongEdge)
                    try {
                        val name = "frame-%04d.jpg".format(downloaded.size + 1)
                        FileOutputStream(File(framesDir, name)).use { out ->
                            scaled.compress(Bitmap.CompressFormat.JPEG, 92, out)
                        }
                        downloaded += StripFrame(downloaded.size + 1, -1, "frames/$name")
                    } finally {
                        if (scaled !== source) scaled.recycle()
                        source.recycle()
                    }
                } finally {
                    staged.delete()
                }
                status("Downloading frames… ${downloaded.size}/${urls.size}")
            }
            frames = downloaded
            info = analyzedInfo
            resolvedKind = StripSource.KIND_BACKEND
            if (frames.isEmpty()) {
                jobDir.deleteRecursively()
                if (cancelled) {
                    publishCancelled("Export cancelled")
                    return
                }
                throw IllegalStateException("No frames were downloaded")
            }
            write(jobDir, page, sourceOf(StripSource.KIND_BACKEND, label, fingerprint), info, settings,
                timestamps, frames, backendUrl)
            return
        }

        val localPath = intent.getStringExtra(EXTRA_LOCAL_PATH)
        @Suppress("DEPRECATION")
        val uri: Uri? = intent.getParcelableExtra(EXTRA_URI)
        val probe: VideoProbe
        val setup: (MediaMetadataRetriever) -> Unit
        if (localPath != null) {
            val file = File(localPath)
            probe = VideoSampling.probeFile(file)
            setup = { it.setDataSource(file.absolutePath) }
        } else {
            val content = uri ?: throw IllegalStateException("Pick a video file before exporting")
            probe = VideoSampling.probeUri(this, content)
            setup = { it.setDataSource(this, content) }
        }
        info = probe.info
        resolvedKind = if (kind == StripSource.KIND_URL) StripSource.KIND_URL else StripSource.KIND_FILE

        if (timestamps.isEmpty()) throw IllegalStateException("Analyze the video before exporting frames")
        val jobDir = newJobDir(page)
        val framesDir = File(jobDir, "frames").apply { mkdirs() }
        val written = ArrayList<StripFrame>()
        status("Extracting ${timestamps.size} frames…")
        VideoSampling.withRetriever { retriever ->
            setup(retriever)
            timestamps.forEachIndexed { index, tMs ->
                if (cancelled) return@withRetriever
                val bitmap = VideoSampling.frameAt(retriever, tMs, settings.longEdgePx)
                if (bitmap != null) {
                    try {
                        val name = "frame-%04d.jpg".format(index + 1)
                        FileOutputStream(File(framesDir, name)).use { out ->
                            bitmap.compress(Bitmap.CompressFormat.JPEG, 92, out)
                        }
                        written += StripFrame(index + 1, tMs, "frames/$name")
                    } finally {
                        bitmap.recycle()
                    }
                }
                status("Extracting frames… ${written.size}/${timestamps.size}")
            }
        }
        if (written.isEmpty()) {
            jobDir.deleteRecursively()
            if (cancelled) {
                publishCancelled("Export cancelled")
                return
            }
            throw IllegalStateException("No frames could be decoded from that video")
        }
        write(jobDir, page, sourceOf(resolvedKind, label.ifBlank { probe.label }, fingerprint.ifBlank { probe.fingerprint }),
            info, settings, timestamps, written, null)
    }

    private fun write(
        jobDir: File,
        page: String,
        source: StripSource,
        info: VideoInfo,
        settings: PlanSettings,
        timestamps: List<Long>,
        frames: List<StripFrame>,
        backendUrl: String?,
    ) {
        val pageSlug = jobDir.parentFile?.name ?: pageSlug(page)
        val earlier = StripManifest.duplicates(earlierManifests(jobDir.parentFile), source.fingerprint)
        val layout = StripGeometry.layout(info, settings.longEdgePx, frames.size)
        val job = StripJob(
            page = pageSlug,
            jobId = jobDir.name,
            source = source,
            info = info,
            settings = settings,
            plan = FramePlan(timestamps, settings),
            layout = layout,
            generatedAtMs = System.currentTimeMillis(),
            backend = backendUrl?.takeIf { it.isNotBlank() },
            earlierExports = earlier,
            frames = frames,
            error = if (cancelled) "Cancelled after ${frames.size} of ${timestamps.size} frames" else null,
        )
        File(jobDir, "manifest.json").writeText(StripManifest.json(job))
        File(jobDir, "FILMSTRIP.md").writeText(StripManifest.markdown(job))
        val summary = "${frames.size} frames · ${layout.frameWidthPx}×${layout.frameHeightPx} · ${layout.stackWidthPx}px wide"
        status("Filmstrip written: $pageSlug/${jobDir.name} — $summary" + if (earlier.isNotEmpty()) " (earlier exports: ${earlier.size})" else "")
        lastStatus = "Filmstrip written: $pageSlug/${jobDir.name} — $summary"
        sendBroadcast(
            Intent(ACTION_EXPORTED).setPackage(packageName)
                .putExtra(EXTRA_DIR, jobDir.absolutePath)
                .putExtra(EXTRA_PAGE, pageSlug)
                .putExtra(EXTRA_FRAME_COUNT, frames.size)
                .putExtra(EXTRA_STACK_WIDTH, layout.stackWidthPx)
                .putExtra(EXTRA_EARLIER, earlier.size)
                .putExtra(EXTRA_CANCELLED, cancelled),
        )
    }

    private fun sourceOf(kind: String, label: String, fingerprint: String): StripSource =
        StripSource(kind, label.ifBlank { "video" }, fingerprint)

    private fun earlierManifests(pageDir: File?): List<String> =
        pageDir?.listFiles { file -> file.isDirectory }?.mapNotNull { dir ->
            File(dir, "manifest.json").takeIf { it.isFile }?.let { runCatching { it.readText() }.getOrNull() }
        } ?: emptyList()

    // ---- storage and plumbing ---------------------------------------------

    private fun download(url: String): File {
        status("Downloading $url…")
        val cache = File(cacheDir, "video-cache").apply { mkdirs() }
        cache.listFiles()?.forEach { it.delete() }
        val target = File(cache, "${Integer.toHexString(url.hashCode())}.mp4")
        try {
            LinkDownloader.download(url, target, { cancelled }) { copied, total ->
                if (!cancelled && total > 0) status("Downloading… ${copied * 100 / total}%")
            }
        } catch (t: Throwable) {
            target.delete()
            throw t
        }
        if (cancelled) {
            target.delete()
            throw DownloadCancelled()
        }
        return target
    }

    private fun framesRoot(): File =
        (getExternalFilesDir(null) ?: filesDir).resolve("figma-frames").apply { mkdirs() }

    private fun newJobDir(page: String): File {
        val root = framesRoot().resolve(pageSlug(page)).apply { mkdirs() }
        val base = SessionIds.newId() + "-frames"
        var candidate = File(root, base)
        var suffix = 2
        while (candidate.exists()) {
            candidate = File(root, "$base-${suffix++}")
        }
        candidate.mkdirs()
        return candidate
    }

    private fun pageSlug(page: String): String {
        val slug = page.trim().lowercase()
            .map { if (it.isLetterOrDigit() || it == '-' || it == '_') it else '-' }
            .joinToString("")
            .trim('-')
            .replace(Regex("-+"), "-")
        return slug.ifBlank { DEFAULT_PAGE }
    }

    private fun startForegroundWith(text: String) {
        val manager = getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= 26) {
            manager.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "Frames", NotificationManager.IMPORTANCE_LOW),
            )
        }
        val notification: Notification = NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("Screen Timeline frames")
            .setContentText(text)
            .setSmallIcon(android.R.drawable.ic_menu_gallery)
            .setOngoing(true)
            .build()
        ServiceCompat.startForeground(
            this, NOTIFICATION_ID, notification,
            if (Build.VERSION.SDK_INT >= 29) ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC else 0,
        )
    }

    /** Reports a cancelled operation: the tab needs a terminal event to stop waiting. */
    private fun publishCancelled(text: String) {
        status(text)
        sendBroadcast(Intent(ACTION_CANCELLED).setPackage(packageName))
    }

    private fun status(text: String) {
        lastStatus = text
        sendBroadcast(Intent(ACTION_STATUS).setPackage(packageName).putExtra(EXTRA_STATUS, text))
    }

    companion object {
        /** Last status line, for the tab to restore after a rotation. */
        @Volatile
        var lastStatus: String? = null

        const val DEFAULT_PAGE = "video-to-frames"

        const val ACTION_ANALYZE = "dev.usemanusai.videosplitter.FRAMES_ANALYZE"
        const val ACTION_EXPORT = "dev.usemanusai.videosplitter.FRAMES_EXPORT"
        const val ACTION_STOP = "dev.usemanusai.videosplitter.FRAMES_STOP"
        const val ACTION_STATUS = "dev.usemanusai.videosplitter.FRAMES_STATUS"
        const val ACTION_ANALYZED = "dev.usemanusai.videosplitter.FRAMES_ANALYZED"
        const val ACTION_EXPORTED = "dev.usemanusai.videosplitter.FRAMES_EXPORTED"
        const val ACTION_FAILED = "dev.usemanusai.videosplitter.FRAMES_FAILED"
        const val ACTION_CANCELLED = "dev.usemanusai.videosplitter.FRAMES_CANCELLED"

        const val EXTRA_SOURCE_KIND = "sourceKind"
        const val EXTRA_URI = "uri"
        const val EXTRA_URL = "url"
        const val EXTRA_LABEL = "label"
        const val EXTRA_FINGERPRINT = "fingerprint"
        const val EXTRA_LOCAL_PATH = "localPath"
        const val EXTRA_BACKEND_URL = "backendUrl"
        const val EXTRA_BACKEND_JOB_ID = "backendJobId"
        const val EXTRA_TIMESTAMPS = "timestamps"
        const val EXTRA_PAGE = "page"
        const val EXTRA_MODE = "mode"
        const val EXTRA_MAX_FRAMES = "maxFrames"
        const val EXTRA_INTERVAL_MS = "intervalMs"
        const val EXTRA_LONG_EDGE = "longEdge"
        const val EXTRA_DURATION_MS = "durationMs"
        const val EXTRA_WIDTH = "width"
        const val EXTRA_HEIGHT = "height"
        const val EXTRA_CUTS = "cuts"
        const val EXTRA_DIR = "dir"
        const val EXTRA_FRAME_COUNT = "frameCount"
        const val EXTRA_STACK_WIDTH = "stackWidth"
        const val EXTRA_EARLIER = "earlier"
        const val EXTRA_CANCELLED = "cancelled"
        const val EXTRA_ERROR = "error"
        const val EXTRA_STATUS = "status"

        const val CHANNEL_ID = "frames"
        const val NOTIFICATION_ID = 43

        private const val ANALYSIS_SAMPLES = 180
    }
}
