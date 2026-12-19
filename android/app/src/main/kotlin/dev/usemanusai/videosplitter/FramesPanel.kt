package dev.usemanusai.videosplitter

import android.app.Activity
import android.content.Intent
import android.content.SharedPreferences
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.os.Build
import android.view.View
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.RadioGroup
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import androidx.core.content.FileProvider
import dev.usemanusai.videosplitter.figma.FrameMode
import dev.usemanusai.videosplitter.figma.FramePlanner
import dev.usemanusai.videosplitter.figma.PlanSettings
import dev.usemanusai.videosplitter.figma.StripManifest
import dev.usemanusai.videosplitter.figma.StripSource
import dev.usemanusai.videosplitter.figma.VideoInfo
import dev.usemanusai.videosplitter.figma.formatSeconds
import java.io.File

/**
 * The "Video → frames" tab: paste a link or pick a video, analyze it, choose the
 * frame plan, and export one horizontal filmstrip sized to the video's aspect
 * ratio — the same seven steps as the video-to-figma tool, without Figma
 * running on the phone.
 */
class FramesPanel(
    private val activity: Activity,
    private val root: View,
) {

    /** Launches the file picker; the activity owns the picker registration. */
    var pickVideo: (() -> Unit)? = null

    private val prefs: SharedPreferences = activity.getSharedPreferences(PREFS, Activity.MODE_PRIVATE)

    private val status: TextView = root.findViewById(R.id.frames_status)
    private val urlField: EditText = root.findViewById(R.id.frames_url)
    private val useLink: Button = root.findViewById(R.id.frames_use_link)
    private val pickButton: Button = root.findViewById(R.id.frames_pick_video)
    private val sourceSummary: TextView = root.findViewById(R.id.frames_source_summary)
    private val analyzeButton: Button = root.findViewById(R.id.frames_analyze)
    private val analysisView: TextView = root.findViewById(R.id.frames_analysis)
    private val modeGroup: RadioGroup = root.findViewById(R.id.frames_mode)
    private val modeScene: View = root.findViewById(R.id.frames_mode_scene)
    private val modeInterval: View = root.findViewById(R.id.frames_mode_interval)
    private val maxField: EditText = root.findViewById(R.id.frames_max)
    private val intervalField: EditText = root.findViewById(R.id.frames_interval)
    private val qualityLabel: TextView = root.findViewById(R.id.frames_quality_label)
    private val qualitySpinner: Spinner = root.findViewById(R.id.frames_quality)
    private val pageField: EditText = root.findViewById(R.id.frames_page)
    private val duplicatesView: TextView = root.findViewById(R.id.frames_duplicates)
    private val extractButton: Button = root.findViewById(R.id.frames_extract)
    private val cancelButton: Button = root.findViewById(R.id.frames_cancel)
    private val shareButton: Button = root.findViewById(R.id.frames_share)
    private val progress: ProgressBar = root.findViewById(R.id.frames_progress)
    private val backendField: EditText = root.findViewById(R.id.frames_backend)
    private val stripSummary: TextView = root.findViewById(R.id.frames_strip_summary)
    private val stripRow: LinearLayout = root.findViewById(R.id.frames_strip)

    private data class Choice(val kind: String, val uri: Uri? = null, val url: String? = null)

    private data class Analysis(
        val kind: String,
        val label: String,
        val fingerprint: String,
        val localPath: String?,
        val backendJobId: String?,
        val backendUrl: String?,
        val info: VideoInfo,
        val cuts: List<Long>,
        val suggestion: PlanSettings,
    )

    private var choice: Choice? = null
    private var analysis: Analysis? = null
    private var lastJob: File? = null

    /** Quality choices; 0 means "adapt to the video". */
    private val qualityChoices = listOf(0, 720, 1080, 1440, 1920, 2160)

    fun bind() {
        qualitySpinner.adapter = ArrayAdapter(
            activity,
            android.R.layout.simple_spinner_item,
            qualityChoices.map { if (it == 0) "Auto (video)" else "$it px" },
        ).apply { setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item) }
        qualitySpinner.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: AdapterView<*>?, view: View?, position: Int, id: Long) {
                prefs.edit().putInt(PREF_QUALITY, position).apply()
            }

            override fun onNothingSelected(parent: AdapterView<*>?) = Unit
        }

        restore()

        pickButton.setOnClickListener { pickVideo?.invoke() }
        useLink.setOnClickListener { useTypedLink() }
        analyzeButton.setOnClickListener { analyze() }
        extractButton.setOnClickListener { extract() }
        cancelButton.setOnClickListener { stop() }
        shareButton.setOnClickListener { share() }

        shareButton.isEnabled = false
        extractButton.isEnabled = false
        status.text = FramesService.lastStatus ?: activity.getString(R.string.frames_idle)
        refreshDuplicates()
    }

    // ---- source ------------------------------------------------------------

    fun onVideoPicked(uri: Uri) {
        choice = Choice(StripSource.KIND_FILE, uri = uri)
        val name = runCatching { VideoSampling.probeUri(activity, uri).label }.getOrNull() ?: uri.lastPathSegment ?: "video"
        sourceSummary.text = "File: $name"
        analysis = null
        extractButton.isEnabled = false
        analyze()
    }

    private fun useTypedLink() {
        val url = urlField.text.toString().trim()
        if (url.isEmpty()) {
            toast("Paste a video link first")
            return
        }
        choice = Choice(StripSource.KIND_URL, url = url)
        sourceSummary.text = if (backend().isNotEmpty() && !LinkDownloader.isProbablyMedia(url)) {
            "Link (through the backend): $url"
        } else {
            "Link: $url"
        }
        analysis = null
        extractButton.isEnabled = false
        analyze()
    }

    private fun analyze() {
        val current = choice ?: run {
            toast("Pick a video file or paste a link first")
            return
        }
        val intent = Intent(activity, FramesService::class.java)
            .setAction(FramesService.ACTION_ANALYZE)
            .putExtra(FramesService.EXTRA_SOURCE_KIND, current.kind)
            .putExtra(FramesService.EXTRA_URL, current.url)
            .putExtra(FramesService.EXTRA_BACKEND_URL, backend())
            .putExtra(FramesService.EXTRA_URI, current.uri)
        start(intent, "Analyzing…")
    }

    private fun extract() {
        val analyzed = analysis ?: run {
            toast("Analyze the video before extracting frames")
            return
        }
        val settings = currentSettings(analyzed)
        val plan = FramePlanner.plan(analyzed.info, analyzed.cuts, settings)
        if (plan.timestampsMs.isEmpty()) {
            toast("That plan produced no frames — widen the interval or allow more frames")
            return
        }
        persist(settings)
        val intent = Intent(activity, FramesService::class.java)
            .setAction(FramesService.ACTION_EXPORT)
            .putExtra(FramesService.EXTRA_SOURCE_KIND, analyzed.kind)
            .putExtra(FramesService.EXTRA_URL, choice?.url)
            .putExtra(FramesService.EXTRA_URI, choice?.uri)
            .putExtra(FramesService.EXTRA_LOCAL_PATH, analyzed.localPath)
            .putExtra(FramesService.EXTRA_LABEL, analyzed.label)
            .putExtra(FramesService.EXTRA_FINGERPRINT, analyzed.fingerprint)
            .putExtra(FramesService.EXTRA_BACKEND_JOB_ID, analyzed.backendJobId)
            .putExtra(FramesService.EXTRA_BACKEND_URL, analyzed.backendUrl)
            .putExtra(FramesService.EXTRA_DURATION_MS, analyzed.info.durationMs)
            .putExtra(FramesService.EXTRA_WIDTH, analyzed.info.width)
            .putExtra(FramesService.EXTRA_HEIGHT, analyzed.info.height)
            .putExtra(FramesService.EXTRA_PAGE, page())
            .putExtra(FramesService.EXTRA_MODE, settings.mode.name)
            .putExtra(FramesService.EXTRA_MAX_FRAMES, settings.maxFrames)
            .putExtra(FramesService.EXTRA_INTERVAL_MS, settings.intervalMs)
            .putExtra(FramesService.EXTRA_LONG_EDGE, settings.longEdgePx)
            .putExtra(FramesService.EXTRA_TIMESTAMPS, plan.timestampsMs.toLongArray())
        start(intent, "Extracting frames…")
    }

    private fun stop() {
        activity.startService(
            Intent(activity, FramesService::class.java).setAction(FramesService.ACTION_STOP),
        )
        setBusy(false)
        status.text = "Cancelling…"
    }

    private fun start(intent: Intent, message: String) {
        if (Build.VERSION.SDK_INT >= 26) activity.startForegroundService(intent) else activity.startService(intent)
        setBusy(true)
        status.text = message
    }

    // ---- service results ---------------------------------------------------

    fun onStatus(text: String) {
        status.text = text
    }

    fun onAnalyzed(intent: Intent) {
        val kind = intent.getStringExtra(FramesService.EXTRA_SOURCE_KIND) ?: StripSource.KIND_FILE
        val info = VideoInfo(
            durationMs = intent.getLongExtra(FramesService.EXTRA_DURATION_MS, 0),
            width = intent.getIntExtra(FramesService.EXTRA_WIDTH, 0),
            height = intent.getIntExtra(FramesService.EXTRA_HEIGHT, 0),
        )
        val cuts = intent.getLongArrayExtra(FramesService.EXTRA_CUTS)?.toList() ?: emptyList()
        val suggestion = PlanSettings(
            mode = runCatching { FrameMode.valueOf(intent.getStringExtra(FramesService.EXTRA_MODE) ?: "") }
                .getOrDefault(FrameMode.SCENE),
            maxFrames = intent.getIntExtra(FramesService.EXTRA_MAX_FRAMES, PlanSettings.DEFAULT_MAX_FRAMES),
            intervalMs = intent.getLongExtra(FramesService.EXTRA_INTERVAL_MS, PlanSettings.DEFAULT_INTERVAL_MS),
            longEdgePx = intent.getIntExtra(FramesService.EXTRA_LONG_EDGE, PlanSettings.DEFAULT_LONG_EDGE_PX),
        )
        analysis = Analysis(
            kind = kind,
            label = intent.getStringExtra(FramesService.EXTRA_LABEL).orEmpty(),
            fingerprint = intent.getStringExtra(FramesService.EXTRA_FINGERPRINT).orEmpty(),
            localPath = intent.getStringExtra(FramesService.EXTRA_LOCAL_PATH),
            backendJobId = intent.getStringExtra(FramesService.EXTRA_BACKEND_JOB_ID),
            backendUrl = intent.getStringExtra(FramesService.EXTRA_BACKEND_URL),
            info = info,
            cuts = cuts,
            suggestion = suggestion,
        )
        applySuggestion(suggestion)
        val mode = if (suggestion.mode == FrameMode.SCENE) "scene cuts" else "every ${suggestion.intervalMs / 1000}s"
        analysisView.text = buildString {
            append("${info.width}×${info.height} · ${formatSeconds(info.durationMs)} · ${cuts.size} scene cuts\n")
            append("Suggested: $mode, up to ${suggestion.maxFrames} frames at ${suggestion.longEdgePx}px long edge")
        }
        if (analysis?.kind == StripSource.KIND_BACKEND) {
            sourceSummary.text = "Backend job: ${analysis?.backendJobId ?: "—"} (${analysis?.label.orEmpty()})"
        } else {
            sourceSummary.text = "Source: ${analysis?.label.orEmpty()}"
        }
        setBusy(false)
        extractButton.isEnabled = true
        refreshDuplicates()
    }

    fun onExported(intent: Intent) {
        setBusy(false)
        val dirPath = intent.getStringExtra(FramesService.EXTRA_DIR) ?: return
        val dir = File(dirPath)
        lastJob = dir
        shareButton.isEnabled = true
        val frames = intent.getIntExtra(FramesService.EXTRA_FRAME_COUNT, 0)
        val width = intent.getIntExtra(FramesService.EXTRA_STACK_WIDTH, 0)
        val earlier = intent.getIntExtra(FramesService.EXTRA_EARLIER, 0)
        val page = intent.getStringExtra(FramesService.EXTRA_PAGE).orEmpty()
        val cancelled = intent.getBooleanExtra(FramesService.EXTRA_CANCELLED, false)
        stripSummary.text = buildString {
            append("$page/${dir.name} — $frames frames")
            if (width > 0) append(", stack ${width}px wide")
            if (earlier > 0) append(" · $earlier earlier export(s) of this video on this page")
            if (cancelled) append(" · cancelled")
        }
        showStrip(dir)
        refreshDuplicates()
    }

    fun onFailed(intent: Intent) {
        setBusy(false)
        val message = intent.getStringExtra(FramesService.EXTRA_ERROR) ?: "Failed"
        status.text = message
    }

    // ---- plan fields -------------------------------------------------------

    private fun applySuggestion(settings: PlanSettings) {
        modeGroup.check(if (settings.mode == FrameMode.SCENE) R.id.frames_mode_scene else R.id.frames_mode_interval)
        maxField.setText(settings.maxFrames.toString())
        intervalField.setText((settings.intervalMs / 1000.0).toString())
        val target = settings.longEdgePx
        val position = qualityChoices.indexOfFirst { it != 0 && it >= target }.let {
            if (it < 0) qualityChoices.indexOfFirst { it == 0 }.coerceAtLeast(0) else it
        }
        qualitySpinner.setSelection(position)
        updatePlanHint()
    }

    private fun currentSettings(analyzed: Analysis): PlanSettings {
        val maxFrames = maxField.text.toString().toIntOrNull()?.coerceIn(1, MAX_FRAMES)
            ?: PlanSettings.DEFAULT_MAX_FRAMES
        val seconds = intervalField.text.toString().toDoubleOrNull()?.takeIf { it > 0 } ?: 1.0
        val position = qualitySpinner.selectedItemPosition.coerceIn(0, qualityChoices.lastIndex)
        val wanted = qualityChoices[position]
        val longEdge = if (wanted > 0) {
            FramePlanner.exportLongEdge(analyzed.info, wanted)
        } else {
            FramePlanner.exportLongEdge(analyzed.info, analyzed.suggestion.longEdgePx)
        }
        return PlanSettings(
            mode = if (modeGroup.checkedRadioButtonId == R.id.frames_mode_interval) FrameMode.INTERVAL else FrameMode.SCENE,
            maxFrames = maxFrames,
            intervalMs = (seconds * 1000).toLong(),
            longEdgePx = longEdge,
        )
    }

    private fun updatePlanHint() {
        val analyzed = analysis ?: return
        val plan = FramePlanner.plan(analyzed.info, analyzed.cuts, currentSettings(analyzed))
        qualityLabel.text = activity.getString(R.string.frames_quality) +
            " — ${plan.timestampsMs.size} frames at ${FramePlanner.exportLongEdge(analyzed.info, currentSettings(analyzed).longEdgePx)}px"
    }

    // ---- destination and duplicates ---------------------------------------

    private fun page(): String = pageField.text.toString().trim().ifBlank { FramesService.DEFAULT_PAGE }

    private fun backend(): String = backendField.text.toString().trim()

    private fun pageDir(): File = File(
        (activity.getExternalFilesDir(null) ?: activity.filesDir).resolve("figma-frames"),
        slug(page()),
    )

    private fun slug(page: String): String = page.trim().lowercase()
        .map { if (it.isLetterOrDigit() || it == '-' || it == '_') it else '-' }
        .joinToString("")
        .trim('-')
        .replace(Regex("-+"), "-")
        .ifBlank { FramesService.DEFAULT_PAGE }

    private fun refreshDuplicates() {
        val analyzed = analysis
        if (analyzed == null) {
            duplicatesView.text = ""
            return
        }
        val manifests = pageDir().listFiles { file -> file.isDirectory }?.mapNotNull { dir ->
            File(dir, "manifest.json").takeIf { it.isFile }?.let { runCatching { it.readText() }.getOrNull() }
        } ?: emptyList()
        val earlier = StripManifest.duplicates(manifests, analyzed.fingerprint)
        duplicatesView.text = when {
            earlier.isEmpty() -> "Page '${page()}' has no earlier export of this video."
            else -> "Page '${page()}' already has ${earlier.size} export(s) of this video: ${earlier.joinToString(", ")}"
        }
    }

    // ---- filmstrip preview and sharing ------------------------------------

    private fun showStrip(dir: File) {
        stripRow.removeAllViews()
        val files = File(dir, "frames").listFiles()?.sortedBy { it.name } ?: return
        if (files.isEmpty()) return
        val analyzed = analysis
        val aspect = analyzed?.info?.aspectRatio?.takeIf { it > 0.1 } ?: (16.0 / 9.0)
        val height = dp(120)
        val width = (height * aspect).toInt().coerceAtLeast(1)
        files.take(MAX_PREVIEW).forEach { file ->
            val view = ImageView(activity).apply {
                layoutParams = LinearLayout.LayoutParams(width, height).apply { marginEnd = dp(6) }
                scaleType = ImageView.ScaleType.CENTER_CROP
                contentDescription = file.name
            }
            stripRow.addView(view)
        }
        Thread {
            files.take(MAX_PREVIEW).forEachIndexed { index, file ->
                val bitmap = thumbnail(file, width * 2, height * 2) ?: return@forEachIndexed
                activity.runOnUiThread {
                    (stripRow.getChildAt(index) as? ImageView)?.setImageBitmap(bitmap)
                }
            }
        }.start()
    }

    private fun thumbnail(file: File, width: Int, height: Int): Bitmap? {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(file.absolutePath, bounds)
        if (bounds.outWidth <= 0) return null
        var sample = 1
        while (bounds.outWidth / (sample * 2) >= width && bounds.outHeight / (sample * 2) >= height) sample *= 2
        return BitmapFactory.decodeFile(file.absolutePath, BitmapFactory.Options().apply { inSampleSize = sample })
    }

    private fun share() {
        val dir = lastJob ?: run {
            toast("Export a filmstrip first")
            return
        }
        val exportDir = File(activity.cacheDir, "figma-exports").apply { mkdirs() }
        val zip = File(exportDir, "${dir.name}.zip")
        ZipUtil.zipDirectory(dir, zip)
        val uri = FileProvider.getUriForFile(activity, "${activity.packageName}.files", zip)
        val send = Intent(Intent.ACTION_SEND).apply {
            type = "application/zip"
            putExtra(Intent.EXTRA_STREAM, uri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        activity.startActivity(Intent.createChooser(send, "Share filmstrip"))
    }

    // ---- plumbing ----------------------------------------------------------

    private fun setBusy(busy: Boolean) {
        progress.visibility = if (busy) View.VISIBLE else View.GONE
        analyzeButton.isEnabled = !busy
        extractButton.isEnabled = !busy && analysis != null
        pickButton.isEnabled = !busy
        useLink.isEnabled = !busy
    }

    private fun restore() {
        pageField.setText(prefs.getString(PREF_PAGE, FramesService.DEFAULT_PAGE))
        backendField.setText(prefs.getString(PREF_BACKEND, ""))
        maxField.setText(prefs.getInt(PREF_MAX, PlanSettings.DEFAULT_MAX_FRAMES).toString())
        intervalField.setText(prefs.getFloat(PREF_INTERVAL, 1.0f).toString())
        val mode = prefs.getString(PREF_MODE, FrameMode.SCENE.name)
        modeGroup.check(if (mode == FrameMode.INTERVAL.name) R.id.frames_mode_interval else R.id.frames_mode_scene)
        qualitySpinner.setSelection(prefs.getInt(PREF_QUALITY, 0).coerceIn(0, qualityChoices.lastIndex))
        modeScene.setOnClickListener { prefs.edit().putString(PREF_MODE, FrameMode.SCENE.name).apply() }
        modeInterval.setOnClickListener { prefs.edit().putString(PREF_MODE, FrameMode.INTERVAL.name).apply() }
        pageField.setOnFocusChangeListener { _, hasFocus ->
            if (!hasFocus) {
                prefs.edit().putString(PREF_PAGE, page()).apply()
                refreshDuplicates()
            }
        }
        maxField.setOnFocusChangeListener { _, hasFocus -> if (!hasFocus) updatePlanHint() }
        intervalField.setOnFocusChangeListener { _, hasFocus -> if (!hasFocus) updatePlanHint() }
    }

    private fun persist(settings: PlanSettings) {
        prefs.edit()
            .putString(PREF_PAGE, page())
            .putString(PREF_BACKEND, backend())
            .putString(PREF_MODE, settings.mode.name)
            .putInt(PREF_MAX, settings.maxFrames)
            .putFloat(PREF_INTERVAL, settings.intervalMs / 1000f)
            .apply()
    }

    private fun dp(value: Int): Int = (value * activity.resources.displayMetrics.density).toInt()

    private fun toast(message: String) {
        Toast.makeText(activity, message, Toast.LENGTH_SHORT).show()
    }

    private companion object {
        const val PREFS = "frames-panel"
        const val PREF_PAGE = "page"
        const val PREF_BACKEND = "backend"
        const val PREF_MODE = "mode"
        const val PREF_MAX = "maxFrames"
        const val PREF_INTERVAL = "interval"
        const val PREF_QUALITY = "quality"
        const val MAX_FRAMES = 200
        const val MAX_PREVIEW = 60
    }
}
