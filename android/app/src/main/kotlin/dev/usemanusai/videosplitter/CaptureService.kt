package dev.usemanusai.videosplitter

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Bitmap
import android.graphics.PixelFormat
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.util.DisplayMetrics
import android.view.WindowManager
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.google.mlkit.vision.common.InputImage
import com.google.mlkit.vision.text.TextRecognition
import com.google.mlkit.vision.text.latin.TextRecognizerOptions
import dev.usemanusai.videosplitter.timeline.DetectionConfig
import dev.usemanusai.videosplitter.timeline.FrameChangeDetector
import java.nio.ByteBuffer
import java.util.concurrent.atomic.AtomicInteger

/**
 * Foreground service that captures the screen through MediaProjection and runs
 * the whole pipeline: change detection, screenshot storage, on-device OCR of
 * every stored frame, and on stop the full agent-session reconstruction.
 */
class CaptureService : Service() {

    private lateinit var projectionManager: MediaProjectionManager
    private var projection: MediaProjection? = null
    private var display: VirtualDisplay? = null
    private var reader: android.media.ImageReader? = null
    private var thread: HandlerThread? = null
    private var handler: Handler? = null
    private var writer: SessionWriter? = null
    private val recognizer by lazy { TextRecognition.getClient(TextRecognizerOptions.DEFAULT_OPTIONS) }
    private val ocrPending = AtomicInteger(0)
    private var visionExecutor: java.util.concurrent.ExecutorService? = null
    private var visionClient: OpenAiVisionClient? = null
    private val visionPending = AtomicInteger(0)
    private var packedBuffer: ByteBuffer? = null

    private lateinit var detector: FrameChangeDetector
    private val pollMs = 250L
    private var startedAt = 0L
    private var running = false

    override fun onCreate() {
        super.onCreate()
        projectionManager = getSystemService(MediaProjectionManager::class.java)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_START -> {
                val data = intent.getParcelableExtra<Intent>(EXTRA_RESULT_DATA)
                val resultCode = intent.getIntExtra(EXTRA_RESULT_CODE, Int.MIN_VALUE)
                if (data != null && resultCode != Int.MIN_VALUE && !running) startCapture(resultCode, data)
            }
            ACTION_STOP -> stopCapture("stopped by user")
            else -> Unit
        }
        return START_NOT_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun startCapture(resultCode: Int, resultData: Intent) {
        thread = HandlerThread("capture").apply { start() }
        handler = Handler(thread!!.looper)

        val metrics = displayMetrics()
        detector = FrameChangeDetector(DetectionConfig(settleMs = 400, burstIntervalMs = 1000))
        val sessionId = SessionIds.newId()
        val prefs = VisionPrefs.load(this)
        val sessionWriter = SessionWriter(
            sessionsDir().resolve(sessionId), settleMs = 400, burstIntervalMs = 1000,
            visionModel = if (prefs.enabled && prefs.apiKey.isNotBlank()) prefs.model else null,
        )
        writer = sessionWriter
        startedAt = System.currentTimeMillis()
        sessionWriter.begin(startedAt, metrics.widthPixels, metrics.heightPixels)

        // Optional vision pass: one blocking call per stored frame on a
        // single background executor, so requests never interleave.
        if (prefs.enabled && prefs.apiKey.isNotBlank()) {
            visionClient = OpenAiVisionClient(prefs.baseUrl, prefs.apiKey, prefs.model)
            visionExecutor = java.util.concurrent.Executors.newSingleThreadExecutor()
        }

        startForeground()

        projection = projectionManager.getMediaProjection(resultCode, resultData)
        projection?.registerCallback(object : MediaProjection.Callback() {
            override fun onStop() {
                handler?.post { stopCapture("projection revoked") }
            }
        }, handler)

        reader = android.media.ImageReader.newInstance(
            metrics.widthPixels, metrics.heightPixels, PixelFormat.RGBA_8888, 2,
        )
        display = projection?.createVirtualDisplay(
            "screen-timeline", metrics.widthPixels, metrics.heightPixels, metrics.densityDpi,
            DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR, reader!!.surface, null, handler,
        )

        running = true
        status("Recording session $sessionId (${metrics.widthPixels}x${metrics.heightPixels})")
        schedulePoll()
    }

    private fun schedulePoll() {
        handler?.postDelayed(pollRunnable, pollMs)
    }

    private val pollRunnable = Runnable {
        if (!running) return@Runnable
        try {
            poll()
        } catch (t: Throwable) {
            status("Capture error: ${t.message}")
        }
        schedulePoll()
    }

    private fun poll() {
        val imageReader = reader ?: return
        val image = imageReader.acquireLatestImage() ?: return
        val bitmap = try {
            val plane = image.planes[0]
            val buffer = plane.buffer
            val pixelStride = plane.pixelStride
            val rowStride = plane.rowStride
            val width = image.width
            val height = image.height
            val packedSize = width * height * pixelStride
            val packed = packedBuffer?.takeIf { it.capacity() >= packedSize }
                ?: ByteBuffer.allocateDirect(packedSize).also { packedBuffer = it }
            packed.clear().limit(packedSize)
            if (rowStride == width * pixelStride) {
                buffer.clear()
                buffer.limit(minOf(buffer.capacity(), packedSize))
                packed.put(buffer)
            } else {
                for (row in 0 until height) {
                    // Raise the limit before moving the position: a padded
                    // row stride puts later row offsets past the old limit.
                    buffer.limit(row * rowStride + width * pixelStride)
                    buffer.position(row * rowStride)
                    packed.put(buffer)
                }
            }
            packed.flip()
            val bitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
            bitmap.copyPixelsFromBuffer(packed)
            bitmap
        } finally {
            image.close()
        }
        val tMs = System.currentTimeMillis()
        val signature = Signature.from(bitmap)
        when (val decision = detector.onFrame(tMs, signature)) {
            is FrameChangeDetector.Decision.State -> storeFrame(bitmap, tMs, "state")
            is FrameChangeDetector.Decision.Sample -> storeFrame(bitmap, tMs, "sample")
            is FrameChangeDetector.Decision.Return -> {
                writer?.writeReturn(tMs, decision.sameAsFrameId, decision.awayMs)
                for (frameId in detector.retractTransient(decision.sameAsFrameId, tMs)) {
                    writer?.dropTransient(tMs, frameId, decision.sameAsFrameId)
                }
            }
            is FrameChangeDetector.Decision.Noise -> Unit
        }
        bitmap.recycle()
    }

    private fun storeFrame(bitmap: Bitmap, tMs: Long, frameClass: String) {
        val sessionWriter = writer ?: return
        val record = sessionWriter.writeFrame(bitmap, tMs, frameClass)
        // OCR the stored pixels off a copy; the original is recycled by the poller.
        val copy = bitmap.copy(Bitmap.Config.ARGB_8888, false) ?: return
        ocrPending.incrementAndGet()
        recognizer.process(InputImage.fromBitmap(copy, 0))
            .addOnSuccessListener { text ->
                sessionWriter.writeOcr(record.id, text.text)
            }
            .addOnFailureListener { status("OCR failed for ${record.id}: ${it.message}") }
            .addOnCompleteListener {
                ocrPending.decrementAndGet()
                copy.recycle()
            }
        // Vision translation of the same frame, on its own serial executor.
        val client = visionClient
        val executor = visionExecutor
        if (client != null && executor != null) {
            val visionCopy = bitmap.copy(Bitmap.Config.ARGB_8888, false)
            if (visionCopy != null) {
                visionPending.incrementAndGet()
                executor.submit {
                    try {
                        sessionWriter.writeVision(record.id, client.analyze(visionCopy))
                    } catch (t: Throwable) {
                        sessionWriter.writeVision(record.id, dev.usemanusai.videosplitter.recon.VisionAnalysis(error = "vision task failed: ${t.message}"))
                    } finally {
                        visionCopy.recycle()
                        visionPending.decrementAndGet()
                    }
                }
            }
        }
    }

    private fun stopCapture(reason: String) {
        if (!running) {
            stopSelf()
            return
        }
        running = false
        handler?.removeCallbacks(pollRunnable)
        val endMs = System.currentTimeMillis()
        val sessionWriter = writer
        writer = null
        try {
            display?.release()
        } catch (_: Throwable) {
        }
        try {
            reader?.close()
        } catch (_: Throwable) {
        }
        try {
            projection?.stop()
        } catch (_: Throwable) {
        }
        if (sessionWriter != null) {
            // Finalize off the main thread so waiting for in-flight OCR and
            // vision calls, and writing the bundle, cannot block the UI.
            Thread {
                try {
                    sessionWriter.finish(endMs, reason) {
                        // Wait, bounded, for OCR and vision tasks already in
                        // flight; late stragglers are reported as unknowns.
                        val deadline = System.currentTimeMillis() + 120_000
                        while (
                            (ocrPending.get() > 0 || visionPending.get() > 0) &&
                            System.currentTimeMillis() < deadline
                        ) {
                            Thread.sleep(200)
                        }
                    }
                    status("Bundle written: ${sessionWriter.dir.name}")
                    bundleWritten()
                } catch (t: Throwable) {
                    status("Finalize failed: ${t.message}")
                } finally {
                    visionExecutor?.shutdown()
                    ServiceCompat.stopForeground(this@CaptureService, ServiceCompat.STOP_FOREGROUND_REMOVE)
                    stopSelf()
                }
            }.start()
            return
        }
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun displayMetrics(): DisplayMetrics {
        val metrics = DisplayMetrics()
        val windowManager = getSystemService(WindowManager::class.java)
        if (Build.VERSION.SDK_INT >= 30) {
            val bounds = windowManager.maximumWindowMetrics.bounds
            metrics.widthPixels = bounds.width()
            metrics.heightPixels = bounds.height()
            metrics.densityDpi = resources.displayMetrics.densityDpi
        } else {
            @Suppress("DEPRECATION")
            windowManager.defaultDisplay.getRealMetrics(metrics)
        }
        return metrics
    }

    private fun startForeground() {
        val manager = getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= 26) {
            manager.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "Screen timeline", NotificationManager.IMPORTANCE_LOW),
            )
        }
        val notification: Notification = NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("Screen Timeline recording")
            .setContentText("Capturing screenshots of real screen changes.")
            .setSmallIcon(android.R.drawable.ic_menu_camera)
            .setOngoing(true)
            .build()
        ServiceCompat.startForeground(
            this, NOTIFICATION_ID, notification,
            if (Build.VERSION.SDK_INT >= 29) ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION else 0,
        )
    }

    private fun status(text: String) {
        lastStatus = text
        sendBroadcast(Intent(ACTION_STATUS).setPackage(packageName).putExtra(EXTRA_STATUS, text))
    }

    private fun bundleWritten() {
        sendBroadcast(Intent(ACTION_BUNDLE_WRITTEN).setPackage(packageName))
    }

    private fun sessionsDir() =
        getExternalFilesDir(null)?.resolve("sessions")?.apply { mkdirs() }
            ?: getDir("sessions", Context.MODE_PRIVATE)

    override fun onDestroy() {
        if (running) stopCapture("service destroyed")
        super.onDestroy()
    }

    companion object {
        const val ACTION_START = "dev.usemanusai.videosplitter.START"
        const val ACTION_STOP = "dev.usemanusai.videosplitter.STOP"
        const val ACTION_STATUS = "dev.usemanusai.videosplitter.STATUS"
        const val ACTION_BUNDLE_WRITTEN = "dev.usemanusai.videosplitter.BUNDLE_WRITTEN"
        const val EXTRA_RESULT_DATA = "result_data"
        const val EXTRA_RESULT_CODE = "result_code"
        const val EXTRA_STATUS = "status"
        const val CHANNEL_ID = "capture"
        const val NOTIFICATION_ID = 41

        @Volatile
        var lastStatus: String? = null
    }
}
