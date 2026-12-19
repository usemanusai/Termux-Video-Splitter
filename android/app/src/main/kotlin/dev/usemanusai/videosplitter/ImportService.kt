package dev.usemanusai.videosplitter

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.media.ImageReader
import android.media.MediaCodec
import android.media.MediaExtractor
import android.media.MediaFormat
import android.net.Uri
import android.os.Build
import android.os.IBinder
import android.provider.DocumentsContract
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.google.mlkit.vision.common.InputImage
import com.google.mlkit.vision.text.TextRecognition
import com.google.mlkit.vision.text.latin.TextRecognizerOptions
import dev.usemanusai.videosplitter.recon.VisionAnalysis
import dev.usemanusai.videosplitter.timeline.DetectionConfig
import dev.usemanusai.videosplitter.timeline.FrameChangeDetector
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicInteger

/**
 * Runs existing media through the exact same pipeline as live capture: a
 * change detector decides which frames are kept, every kept frame is OCR'd
 * (and optionally vision-translated), and on completion the bundle gets the
 * full reconstruction, clone spec included.
 *
 * Two import modes:
 *  - a video file of any format the device decodes, sampled by change
 *    detection rather than blindly every N seconds
 *  - a folder tree of screenshots, ordered by file modification time
 */
class ImportService : Service() {

    private val recognizer by lazy { TextRecognition.getClient(TextRecognizerOptions.DEFAULT_OPTIONS) }
    private var writer: SessionWriter? = null
    private var detector: FrameChangeDetector? = null
    private var visionClient: OpenAiVisionClient? = null
    private var visionExecutor: java.util.concurrent.ExecutorService? = null
    private val ocrPending = AtomicInteger(0)
    private val visionPending = AtomicInteger(0)
    private val packed = ImageFrames.Packed()
    private val importLog = StringBuilder()
    private var screenW = 0
    private var screenH = 0
    private var startedAt = 0L
    private var lastFrameMs = 0L
    private val importRunning = java.util.concurrent.atomic.AtomicBoolean(false)
    @Volatile
    private var cancelled = false

    override fun onCreate() {
        super.onCreate()
        // The worker process needs its own recorder: a Java crash here is
        // invisible to the UI process otherwise.
        CrashReporter.install(this)
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_IMPORT_VIDEO, ACTION_IMPORT_FOLDER -> {
                // A startForegroundService delivery must always be answered
                // with startForeground — even when the command turns out to
                // be a duplicate we ignore — or Android crashes the app.
                startImportForeground()
                val uri = intent.getParcelableExtra<Uri>(EXTRA_URI) ?: return START_NOT_STICKY
                val isVideo = intent.action == ACTION_IMPORT_VIDEO
                startImport(if (isVideo) "import:video" else "import:screens", uri, isVideo)
            }
            ACTION_STOP -> {
                cancelled = true
            }
        }
        return START_NOT_STICKY
    }

    private fun startImport(source: String, uri: Uri, isVideo: Boolean) {
        // One import at a time, decided atomically: a second tap while an
        // import runs is reported, never started, and never crashes.
        if (!importRunning.compareAndSet(false, true)) {
            status("An import is already running — stop it first or wait for it to finish")
            return
        }
        ImportTracker.setRunning(this, true)
        cancelled = false
        importLog.setLength(0)
        importLog.append("start source=$source\n")
        val prefs = VisionPrefs.load(this)
        if (prefs.enabled && prefs.apiKey.isNotBlank()) {
            visionClient = OpenAiVisionClient(prefs.baseUrl, prefs.apiKey, prefs.model)
            visionExecutor = Executors.newSingleThreadExecutor()
        }
        val sessionId = SessionIds.newId() + "-import"
        val sessionWriter = SessionWriter(
            importDir().resolve(sessionId), settleMs = 400, burstIntervalMs = 1000,
            visionModel = if (prefs.enabled && prefs.apiKey.isNotBlank()) prefs.model else null,
            source = source,
        )
        writer = sessionWriter
        startedAt = System.currentTimeMillis()
        flushLog(sessionWriter.dir)
        // Reset per-import tracking: a stale end time from a previous import
        // on this service instance must never leak into this session.
        lastFrameMs = 0L
        var failure: String? = null
        Thread {
            // Any uncaught crash during import (including OOM) is written to
            // a file the user can share, before the system handler runs.
            val previous = Thread.getDefaultUncaughtExceptionHandler()
            Thread.setDefaultUncaughtExceptionHandler { thread, error ->
                try {
                    val stack = java.io.StringWriter().also { error.printStackTrace(java.io.PrintWriter(it)) }.toString()
                    File(importDir(), "last-import-crash.txt").writeText(
                        "time: ${System.currentTimeMillis()}\nthread: ${thread.name}\n${stack}\n",
                    )
                } catch (_: Throwable) {
                }
                previous?.uncaughtException(thread, error)
            }
            try {
                if (isVideo) importVideo(uri, sessionWriter) else importFolder(uri, sessionWriter)
            } catch (t: Throwable) {
                failure = t.message ?: t.javaClass.simpleName
                status("Import failed: $failure")
            } finally {
                Thread.setDefaultUncaughtExceptionHandler(previous)
            }
            finalizeImport(sessionWriter, failure)
        }.start()
    }

    // ---- video import -----------------------------------------------------

    private fun importVideo(uri: Uri, sessionWriter: SessionWriter) {
        val extractor = MediaExtractor()
        var codec: MediaCodec? = null
        var reader: ImageReader? = null
        try {
            extractor.setDataSource(applicationContext, uri, null)
            var track = -1
            var format: MediaFormat? = null
            for (i in 0 until extractor.trackCount) {
                val candidate = extractor.getTrackFormat(i)
                if (candidate.getString(MediaFormat.KEY_MIME)?.startsWith("video/") == true) {
                    track = i
                    format = candidate
                    break
                }
            }
            if (track < 0 || format == null) {
                status("Import failed: no video track in that file")
                return
            }
            extractor.selectTrack(track)
            val mime = format.getString(MediaFormat.KEY_MIME)!!
            if (!FAST_DECODE) {
                importLog.append("using safe sampling (no decoder surface)\n")
                importVideoSafe(uri, sessionWriter)
                return
            }
            val width = format.getInteger(MediaFormat.KEY_WIDTH)
            val height = format.getInteger(MediaFormat.KEY_HEIGHT)
            // Very large resolutions can exceed what the decoder surface can
            // allocate (and can fail hard, not gracefully): fall back to safe
            // sparse sampling instead of crashing the app.
            if (width > 4096 || height > 4096 || width <= 0 || height <= 0) {
                status("Video is ${width}x${height}; using safe sparse sampling")
                importVideoSafe(uri, sessionWriter)
                return
            }
            // Frames are stored at a working resolution of at most 1080 px
            // wide: OCR and vision read them just as well, and memory use
            // stays constant no matter how large or long the video is.
            val workW = minOf(width, 1080)
            val workH = height * workW / width
            screenW = workW
            screenH = workH

            reader = try {
                ImageReader.newInstance(width, height, android.graphics.PixelFormat.RGBA_8888, 2)
            } catch (t: Throwable) {
                importLog.append("ImageReader failed: ${t.message}\n")
                status("Decoder surface unavailable (${t.message}); falling back to safe sampling")
                importVideoSafe(uri, sessionWriter)
                return
            }
            val decoder = try {
                MediaCodec.createDecoderByType(mime)
            } catch (t: Throwable) {
                importLog.append("decoder creation failed: ${t.message}\n")
                status("No decoder for $mime (${t.message}); falling back to safe sampling")
                importVideoSafe(uri, sessionWriter)
                return
            }
            codec = decoder
            try {
                decoder.configure(format, reader.surface, null, 0)
                decoder.start()
            } catch (t: Throwable) {
                importLog.append("decoder configure failed: ${t.message}\n")
                status("Decoder rejected this stream (${t.message}); falling back to safe sampling")
                try {
                    decoder.release()
                } catch (_: Throwable) {
                }
                codec = null
                importVideoSafe(uri, sessionWriter)
                return
            }
            importLog.append("track=$track mime=$mime ${width}x${height}\n")
            status("Importing video (${width}x${height}, $mime)…")

            val info = MediaCodec.BufferInfo()
            var inputDone = false
            var outputDone = false
            var samplesRead = 0L
            var framesRendered = 0L
            var imagesAcquired = 0L
            var nextSampleUs = -1L
            var maxPtsUs = -1L
            val intervalUs = 1_000_000L // sample candidate frames once per second
            while (!outputDone && !cancelled) {
                if (!inputDone) {
                    val inIdx = decoder.dequeueInputBuffer(10_000)
                    if (inIdx >= 0) {
                        val inputBuffer = decoder.getInputBuffer(inIdx)!!
                        val size = extractor.readSampleData(inputBuffer, 0)
                        if (size < 0) {
                            importLog.append("sample read exhausted after $samplesRead samples at ")
                                .append(extractor.sampleTime).append(" µs\n")
                            decoder.queueInputBuffer(inIdx, 0, 0, 0, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
                            inputDone = true
                        } else {
                            samplesRead++
                            decoder.queueInputBuffer(inIdx, 0, size, extractor.sampleTime, 0)
                            extractor.advance()
                        }
                    }
                }
                val outIdx = decoder.dequeueOutputBuffer(info, 10_000)
                when {
                    outIdx == MediaCodec.INFO_TRY_AGAIN_LATER -> Unit
                    outIdx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> Unit
                    outIdx >= 0 -> {
                        val ptsUs = info.presentationTimeUs
                        val isConfig = (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0
                        val due = !isConfig && info.size > 0 && (nextSampleUs < 0 || ptsUs >= nextSampleUs)
                        if (due) {
                            nextSampleUs = ptsUs + intervalUs
                            framesRendered++
                            maxPtsUs = maxOf(maxPtsUs, ptsUs)
                            decoder.releaseOutputBuffer(outIdx, true)
                            val image = awaitImage(reader, 200)
                            if (image != null) {
                                imagesAcquired++
                                val full = ImageFrames.toBitmap(image, packed)
                                image.close()
                                // Downscale immediately and recycle the
                                // full-resolution frame: this is what keeps
                                // imports of any size and length alive.
                                val bitmap = if (full.width > workW) {
                                    Bitmap.createScaledBitmap(full, workW, workH, true)
                                } else {
                                    full
                                }
                                if (bitmap !== full) full.recycle()
                                try {
                                    processFrame(bitmap, startedAt + ptsUs / 1000, sessionWriter)
                                } finally {
                                    bitmap.recycle()
                                }
                            } else {
                                importLog.append("no image acquired for rendered frame at ")
                                    .append(ptsUs).append(" µs\n")
                            }
                        } else {
                            decoder.releaseOutputBuffer(outIdx, false)
                        }
                        if ((info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0) outputDone = true
                    }
                }
            }
            if (maxPtsUs >= 0) lastFrameMs = startedAt + maxPtsUs / 1000
            importLog.append("summary: samples=$samplesRead rendered=$framesRendered acquired=$imagesAcquired kept=")
                .append(sessionWriter.countsSummary()).append('\n')
            if (cancelled) status("Import cancelled")
        } finally {
            try {
                codec?.stop()
            } catch (_: Throwable) {
            }
            try {
                codec?.release()
            } catch (_: Throwable) {
            }
            try {
                extractor.release()
            } catch (_: Throwable) {
            }
            try {
                reader?.close()
            } catch (_: Throwable) {
            }
        }
    }

    /**
     * Fallback path for videos the surface decoder cannot take (very large
     * resolutions, unsupported codecs): sparse sampling through
     * MediaMetadataRetriever, one candidate frame per second. Slow for long
     * videos, but it cannot crash on allocation and keeps the exact same
     * downstream pipeline.
     */
    /**
     * Safe sampling: decodes candidate frames through MediaMetadataRetriever,
     * which never allocates a decoder output surface and therefore cannot
     * abort the process the way a surface-backed decoder can. Runs in the
     * isolated ":import" process, so even a native abort in the media stack
     * cannot take the UI down.
     */
    private fun importVideoSafe(uri: Uri, sessionWriter: SessionWriter) {
        val retriever = android.media.MediaMetadataRetriever()
        // Hold the descriptor open for the retriever's whole lifetime: a
        // provider that closes it mid-decode is one of the ways the native
        // media stack aborts, and an explicit descriptor removes that risk.
        var descriptor: android.content.res.AssetFileDescriptor? = null
        try {
            descriptor = contentResolver.openAssetFileDescriptor(uri, "r")
            // The descriptor form needs a known length: many providers report
            // UNKNOWN_LENGTH (-1), which the media stack cannot use.
            if (descriptor != null && descriptor.length > 0 && descriptor.startOffset == 0L) {
                retriever.setDataSource(descriptor.fileDescriptor, descriptor.startOffset, descriptor.length)
                importLog.append("source: explicit descriptor length=${descriptor.length}\n")
            } else {
                importLog.append("source: provider stream (length=${descriptor?.length ?: -1})\n")
                retriever.setDataSource(applicationContext, uri)
            }
            val durationMs = retriever.extractMetadata(
                android.media.MediaMetadataRetriever.METADATA_KEY_DURATION,
            )?.toLongOrNull() ?: 0L
            importLog.append("safe sampling: duration=${durationMs}ms\n")
            if (durationMs <= 0) {
                status("Import failed: the video's duration could not be read")
                return
            }
            var workW = 0
            var workH = 0
            // Sample density: one candidate per second, capped so an
            // extremely long recording still finishes in a reasonable time.
            val stepMs = maxOf(1000L, durationMs / MAX_SAFE_SAMPLES)
            var mediaMs = 0L
            var examined = 0L
            var approximateFrames = 0L
            var previousKept = -1
            while (mediaMs < durationMs && !cancelled) {
                // OPTION_CLOSEST decodes the frame nearest the requested time,
                // so the timestamp we record for it is the time it really was
                // on screen. A keyframe-only fallback is used when exact
                // decoding fails, and that approximation is logged.
                var exact = true
                val frame = try {
                    retriever.getFrameAtTime(mediaMs * 1000, android.media.MediaMetadataRetriever.OPTION_CLOSEST)
                } catch (t: Throwable) {
                    importLog.append("exact frame at ${mediaMs}ms failed: ${t.message}\n")
                    exact = false
                    null
                } ?: try {
                    exact = false
                    retriever.getFrameAtTime(mediaMs * 1000, android.media.MediaMetadataRetriever.OPTION_CLOSEST_SYNC)
                } catch (t: Throwable) {
                    importLog.append("keyframe at ${mediaMs}ms failed: ${t.message}\n")
                    null
                }
                if (frame != null && !exact) approximateFrames++
                if (frame != null) {
                    if (workW == 0) {
                        workW = minOf(frame.width, 1080)
                        workH = frame.height * workW / frame.width
                        screenW = workW
                        screenH = workH
                        importLog.append("working resolution ${workW}x$workH\n")
                    }
                    val bitmap = if (frame.width > workW) {
                        Bitmap.createScaledBitmap(frame, workW, workH, true)
                    } else {
                        frame
                    }
                    try {
                        val before = writer?.countsSummary()
                        processFrame(bitmap, startedAt + mediaMs, sessionWriter)
                        if (writer?.countsSummary() != before) previousKept = examined.toInt()
                    } catch (t: Throwable) {
                        importLog.append("process at ${mediaMs}ms failed: ${t.message}\n")
                    } finally {
                        bitmap.recycle()
                        if (bitmap !== frame) frame.recycle()
                    }
                }
                examined++
                lastFrameMs = startedAt + mediaMs
                if (examined % 10 == 0L) flushLog(sessionWriter.dir)
                if (examined % 15 == 0L) {
                    status("Safe sampling… ${mediaMs / 1000} s of ${durationMs / 1000} s (${sessionWriter.countsSummary()})")
                }
                mediaMs += stepMs
            }
            importLog.append(
                "safe sampling done: examined=$examined approximate=$approximateFrames lastKeptIndex=$previousKept\n",
            )
            status("Safe sampling finished: examined $examined frames, ${sessionWriter.countsSummary()}")
        } finally {
            flushLog(sessionWriter.dir)
            try {
                retriever.release()
            } catch (_: Throwable) {
            }
            try {
                descriptor?.close()
            } catch (_: Throwable) {
            }
        }
    }

    private fun awaitImage(reader: ImageReader, timeoutMs: Long): android.media.Image? {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline) {
            reader.acquireLatestImage()?.let { return it }
            Thread.sleep(5)
        }
        return null
    }

    // ---- screenshot folder import -----------------------------------------

    private fun importFolder(treeUri: Uri, sessionWriter: SessionWriter) {
        val entries = mutableListOf<Entry>()
        collectImages(treeUri, DocumentsContract.getTreeDocumentId(treeUri), entries, depth = 0)
        entries.sortWith(compareBy({ it.lastModified }, { it.name }))
        if (entries.isEmpty()) {
            status("No screenshots found in that folder")
            return
        }
        // The session's time origin is the oldest screenshot, so file mtimes
        // become non-negative offsets on the timeline. Files with unknown
        // (zero or negative) mtimes get synthetic sequential times instead of
        // dragging the origin to the Unix epoch.
        val sanitized = if (entries.any { it.lastModified <= 0 }) {
            val base = System.currentTimeMillis() - entries.size * 1000L
            entries.mapIndexed { index, entry -> entry to base + index * 1000L }
        } else {
            entries.map { it to it.lastModified }
        }
        startedAt = sanitized.minOf { it.second }
        status("Importing ${entries.size} screenshots…")
        var lastTMs = 0L
        for ((entry, tMs) in sanitized) {
            if (cancelled) break
            val documentUri = DocumentsContract.buildDocumentUriUsingTree(treeUri, entry.documentId)
            val bitmap = try {
                val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                contentResolver.openInputStream(documentUri)?.use { BitmapFactory.decodeStream(it, null, bounds) }
                if (bounds.outWidth <= 0) {
                    status("Skipped ${entry.name}: not a decodable image")
                    null
                } else {
                    val options = BitmapFactory.Options().apply {
                        inSampleSize = sampleSizeFor(bounds.outWidth, bounds.outHeight)
                    }
                    contentResolver.openInputStream(documentUri)?.use { BitmapFactory.decodeStream(it, null, options) }
                }
            } catch (t: Throwable) {
                status("Skipped ${entry.name}: ${t.message}")
                null
            } ?: continue
            try {
                screenW = bitmap.width
                screenH = bitmap.height
                // File mtimes can collide or arrive out of order; timestamps
                // must be strictly increasing for the timeline to make sense.
                // Synthetic or colliding times are forced strictly increasing.
                val stamped = maxOf(tMs, lastTMs + 1)
                lastTMs = stamped
                lastFrameMs = stamped
                processFrame(bitmap, stamped, sessionWriter)
            } finally {
                bitmap.recycle()
            }
        }
    }

    private data class Entry(
        val documentId: String,
        val name: String,
        val mime: String,
        val lastModified: Long,
    )

    private fun collectImages(treeUri: Uri, parentDocId: String, out: MutableList<Entry>, depth: Int) {
        if (depth > 8 || cancelled) return
        val childrenUri = DocumentsContract.buildChildDocumentsUriUsingTree(treeUri, parentDocId)
        val projection = arrayOf(
            DocumentsContract.Document.COLUMN_DISPLAY_NAME,
            DocumentsContract.Document.COLUMN_MIME_TYPE,
            DocumentsContract.Document.COLUMN_DOCUMENT_ID,
            DocumentsContract.Document.COLUMN_LAST_MODIFIED,
        )
        contentResolver.query(childrenUri, projection, null, null, null)?.use { cursor ->
            while (cursor.moveToNext()) {
                val name = cursor.getString(cursor.getColumnIndexOrThrow(DocumentsContract.Document.COLUMN_DISPLAY_NAME)) ?: continue
                val mime = cursor.getString(cursor.getColumnIndexOrThrow(DocumentsContract.Document.COLUMN_MIME_TYPE)) ?: ""
                val docId = cursor.getString(cursor.getColumnIndexOrThrow(DocumentsContract.Document.COLUMN_DOCUMENT_ID))
                if (mime == DocumentsContract.Document.MIME_TYPE_DIR) {
                    collectImages(treeUri, docId, out, depth + 1)
                    continue
                }
                val isImage = mime.startsWith("image/") ||
                    name.lowercase().endsWith(".jpg") || name.lowercase().endsWith(".jpeg") ||
                    name.lowercase().endsWith(".png") || name.lowercase().endsWith(".webp")
                if (!isImage) continue
                val lastModified = cursor.getLong(cursor.getColumnIndexOrThrow(DocumentsContract.Document.COLUMN_LAST_MODIFIED))
                out += Entry(docId, name, mime, lastModified)
            }
        }
    }

    private fun sampleSizeFor(width: Int, height: Int): Int {
        if (width <= 0 || height <= 0) return 1
        var sample = 1
        while (width / (sample * 2) >= 720 || height / (sample * 2) >= 720) sample *= 2
        return sample
    }

    // ---- shared frame pipeline (same semantics as live capture) -----------

    private fun processFrame(bitmap: Bitmap, tMs: Long, sessionWriter: SessionWriter) {
        // The session is created by the first frame that actually gets here —
        // an import that never decodes anything never writes a bundle.
        if (!sessionWriter.began) {
            sessionWriter.begin(startedAt, screenW, screenH)
        }
        val signature = Signature.from(bitmap)
        when (val decision = detector().onFrame(tMs, signature)) {
            is FrameChangeDetector.Decision.State -> storeFrame(bitmap, tMs, "state", sessionWriter)
            is FrameChangeDetector.Decision.Sample -> storeFrame(bitmap, tMs, "sample", sessionWriter)
            is FrameChangeDetector.Decision.Return -> {
                sessionWriter.writeReturn(tMs, decision.sameAsFrameId, decision.awayMs)
                for (frameId in detector().retractTransient(decision.sameAsFrameId, tMs)) {
                    sessionWriter.dropTransient(tMs, frameId, decision.sameAsFrameId)
                }
            }
            is FrameChangeDetector.Decision.Noise -> Unit
        }
        status("Importing… ${sessionWriter.countsSummary()}")
    }

    private fun detector(): FrameChangeDetector {
        detector?.let { return it }
        return FrameChangeDetector(DetectionConfig(settleMs = 400, burstIntervalMs = 1000)).also { detector = it }
    }

    private fun storeFrame(bitmap: Bitmap, tMs: Long, frameClass: String, sessionWriter: SessionWriter) {
        val record = sessionWriter.writeFrame(bitmap, tMs, frameClass)
        val copy = bitmap.copy(Bitmap.Config.ARGB_8888, false) ?: return
        ocrPending.incrementAndGet()
        recognizer.process(InputImage.fromBitmap(copy, 0))
            .addOnSuccessListener { text ->
                try {
                    sessionWriter.writeOcr(record.id, text.text)
                    val lines = text.textBlocks.flatMap { block ->
                        block.lines.mapNotNull { line ->
                            val box = line.boundingBox ?: return@mapNotNull null
                            dev.usemanusai.videosplitter.recon.OcrLineBox(
                                text = line.text, x = box.left, y = box.top,
                                width = box.width(), height = box.height(),
                            )
                        }
                    }
                    sessionWriter.writeOcrLayout(record.id, dev.usemanusai.videosplitter.recon.OcrLayout(screenW, screenH, lines))
                } catch (t: Throwable) {
                    status("OCR processing failed for ${record.id}: ${t.message}")
                }
            }
            .addOnFailureListener { status("OCR failed for ${record.id}: ${it.message}") }
            .addOnCompleteListener {
                ocrPending.decrementAndGet()
                copy.recycle()
            }
        val client = visionClient
        val executor = visionExecutor
        if (client != null && executor != null) {
            if (visionPending.get() >= CaptureService.VISION_QUEUE_LIMIT) {
                sessionWriter.writeVision(record.id, VisionAnalysis(error = "vision queue full; frame kept as OCR-only"))
            } else {
                val jpeg = ByteArrayOutputStream().use { out ->
                    bitmap.compress(Bitmap.CompressFormat.JPEG, 70, out)
                    out.toByteArray()
                }
                val pending = visionPending
                pending.incrementAndGet()
                executor.submit {
                    try {
                        val decoded = BitmapFactory.decodeByteArray(jpeg, 0, jpeg.size)
                        val analysis = if (decoded != null) {
                            try {
                                client.analyze(decoded)
                            } finally {
                                decoded.recycle()
                            }
                        } else {
                            VisionAnalysis(error = "queued frame could not be decoded")
                        }
                        sessionWriter.writeVision(record.id, analysis)
                    } catch (t: Throwable) {
                        sessionWriter.writeVision(record.id, VisionAnalysis(error = "vision task failed: ${t.message}"))
                    } finally {
                        pending.decrementAndGet()
                    }
                }
            }
        }
    }

    private fun finalizeImport(sessionWriter: SessionWriter, failure: String?) {
        try {
            writeImportLog(sessionWriter.dir)
            if (!sessionWriter.began) {
                // The empty session folder stays in the list with its log
                // inside, so the failure is diagnosable instead of silent.
                status("Import produced no frames — see IMPORT-LOG.txt in the session folder${failure?.let { " ($it)" } ?: ""}")
                return
            }
            val endReason = when {
                failure != null -> "import failed: $failure"
                cancelled -> "import cancelled"
                else -> "import finished"
            }
            val endMs = maxOf(lastFrameMs, sessionWriter.beganAt + 1000)
            sessionWriter.finish(endMs, endReason) {
                val deadline = System.currentTimeMillis() + 120_000
                while ((ocrPending.get() > 0 || visionPending.get() > 0) && System.currentTimeMillis() < deadline) {
                    Thread.sleep(200)
                }
            }
            val client = visionClient
            if (client != null && !cancelled) {
                try {
                    val spec = CloneSpecSynthesizer.synthesize(
                        client,
                        File(sessionWriter.dir, "RECONSTRUCTION.md").readText(),
                        File(sessionWriter.dir, "agent_trace.jsonl").readText(),
                    )
                    File(sessionWriter.dir, "CLONE_SPEC.md").writeText(spec)
                } catch (t: Throwable) {
                    status("Clone-spec synthesis failed: ${t.message}")
                }
            }
            if (failure == null) status("Bundle written: ${sessionWriter.dir.name}")
        } catch (t: Throwable) {
            status("Finalize failed: ${t.message}")
        } finally {
            visionExecutor?.shutdownNow()
            writer = null
            importRunning.set(false)
            ImportTracker.setRunning(this, false)
            ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
            sendBroadcast(Intent(ACTION_BUNDLE_WRITTEN).setPackage(packageName))
            stopSelf()
        }
    }

    /** Appends the in-memory log to disk immediately: a native abort mid-import
     *  must still leave a readable trail. */
    private fun flushLog(dir: File) {
        try {
            File(dir, "IMPORT-LOG.txt").writeText(importLog.toString())
        } catch (_: Throwable) {
        }
    }

    private fun writeImportLog(dir: File) {
        try {
            importLog.insert(0, "import ${dir.name}\n")
            File(dir, "IMPORT-LOG.txt").writeText(importLog.toString())
        } catch (_: Throwable) {
        }
    }

    private fun importDir() =
        getExternalFilesDir(null)?.resolve("sessions")?.apply { mkdirs() }
            ?: getDir("sessions", android.content.Context.MODE_PRIVATE)

    private fun startImportForeground() {
        val manager = getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= 26) {
            manager.createNotificationChannel(
                NotificationChannel(CHANNEL_ID, "Import", NotificationManager.IMPORTANCE_LOW),
            )
        }
        val notification: Notification = NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle("Screen Timeline import")
            .setContentText("Running media through the screen-timeline pipeline.")
            .setSmallIcon(android.R.drawable.ic_menu_gallery)
            .setOngoing(true)
            .build()
        ServiceCompat.startForeground(
            this, NOTIFICATION_ID, notification,
            if (Build.VERSION.SDK_INT >= 29) ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC else 0,
        )
    }

    private fun status(text: String) {
        CaptureService.lastStatus = text
        StatusStore.write(this, text)
        sendBroadcast(Intent(ACTION_STATUS).setPackage(packageName).putExtra(CaptureService.EXTRA_STATUS, text))
    }

    companion object {
        const val ACTION_IMPORT_VIDEO = "dev.usemanusai.videosplitter.IMPORT_VIDEO"
        const val ACTION_IMPORT_FOLDER = "dev.usemanusai.videosplitter.IMPORT_FOLDER"
        const val ACTION_STOP = "dev.usemanusai.videosplitter.IMPORT_STOP"
        const val ACTION_STATUS = "dev.usemanusai.videosplitter.IMPORT_STATUS"
        const val ACTION_BUNDLE_WRITTEN = "dev.usemanusai.videosplitter.IMPORT_BUNDLE_WRITTEN"
        const val EXTRA_URI = "uri"
        /** Fast surface decoding is opt-in: it can abort the process on some streams. */
        const val FAST_DECODE = false
        /** Upper bound on candidate frames examined per import. */
        const val MAX_SAFE_SAMPLES = 3600L
        const val CHANNEL_ID = "import"
        const val NOTIFICATION_ID = 42
    }
}
