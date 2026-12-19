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
import dev.usemanusai.videosplitter.figma.MiniJson
import dev.usemanusai.videosplitter.figma.PlanSettings
import dev.usemanusai.videosplitter.figma.StripManifest
import dev.usemanusai.videosplitter.figma.StripSource
import dev.usemanusai.videosplitter.figma.VideoInfo
import dev.usemanusai.videosplitter.figma.asJsonInt
import dev.usemanusai.videosplitter.figma.asJsonList
import dev.usemanusai.videosplitter.figma.asJsonLong
import dev.usemanusai.videosplitter.figma.asJsonMap
import dev.usemanusai.videosplitter.figma.asJsonString
import dev.usemanusai.videosplitter.figma.formatSeconds
import dev.usemanusai.videosplitter.recon.Json
import java.io.File

/**
 * The "Video → frames" tab: paste a link or pick a video, analyze it, choose the
 * frame plan, and export one horizontal filmstrip sized to the video's aspect
 * ratio — the same seven steps as the video-to-figma tool, without Figma
 * running on the phone.
 *
 * The source, the analysis result and the last export are persisted, so a
 * rotation (or the activity being recreated while the service works) does not
 * strand the user with a disabled export button.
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
        restoreState()

        pickButton.setOnClickListener { pickVideo?.invoke() }
        useLink.setOnClickListener { useTypedLink() }
        analyzeButton.setOnClickListener { analyze() }
        extractButton.setOnClickListener { extract() }
        cancelButton.setOnClickListener { stop() }
        shareButton.setOnClickListener { share() }

        status.text = FramesService.lastStatus ?: activity.getString(R.string.frames_idle)
        refreshDuplicates()
    }

    // ---- source ------------------------------------------------------------

    fun onVideoPicked(uri: Uri) {
        choice = Choice(StripSource.KIND_FILE, uri = uri)
        analysis = null
        renderSource()
        setBusy(false)
        extractButton.isEnabled = false
        persistState()
        analyze()
    }

    private fun useTypedLink() {
        val url = urlField.text.toString().trim()
        if (url.isEmpty()) {
            toast("Paste a video link first")
            return
        }
        choice = Choice(StripSource.KIND_URL, url = url)
        analysis = null
        renderSource()
        extractButton.isEnabled = false
        persistState()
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
        persistState()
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
        // Reaching the service matters more than local bookkeeping: after a
        // rotation this panel is new while the job still runs.
        activity.startService(
            Intent(activity, FramesService::class.java).setAction(FramesService.ACTION_STOP),
        )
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
            kind = intent.getStringExtra(FramesService.EXTRA_SOURCE_KIND) ?: StripSource.KIND_FILE,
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
        renderAnalysis()
        setBusy(false)
        extractButton.isEnabled = true
        refreshDuplicates()
        persistState()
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
        persistState()
    }

    fun onFailed(intent: Intent) {
        setBusy(false)
        val message = intent.getStringExtra(FramesService.EXTRA_ERROR) ?: "Failed"
        status.text = message
    }

    fun onCancelled() {
        setBusy(false)
        status.text = "Cancelled"
    }

    // ---- plan fields -------------------------------------------------------

    private fun applySuggestion(settings: PlanSettings) {
        modeGroup.check(if (settings.mode == FrameMode.SCENE) R.id.frames_mode_scene else R.id.frames_mode_interval)
        maxField.setText(settings.maxFrames.toString())
        intervalField.setText((settings.intervalMs / 1000.0).toString())
        val target = settings.longEdgePx
        val position = qualityChoices.indexOfFirst { it != 0 && it >= target }
        qualitySpinner.setSelection(if (position < 0) 0 else position)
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
        val settings = currentSettings(analyzed)
        val plan = FramePlanner.plan(analyzed.info, analyzed.cuts, settings)
        qualityLabel.text = activity.getString(R.string.frames_quality) +
            " — ${plan.timestampsMs.size} frames at ${settings.longEdgePx}px"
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

    // ---- rendering ---------------------------------------------------------

    private fun renderSource() {
        val analyzed = analysis
        val current = choice
        sourceSummary.text = when {
            analyzed != null -> analysisSourceLine(analyzed)
            current == null -> activity.getString(R.string.frames_no_source)
            current.url != null -> "Link: ${current.url}"
            else -> "File selected"
        }
    }

    private fun analysisSourceLine(analyzed: Analysis): String = when {
        analyzed.kind == StripSource.KIND_BACKEND ->
            "Backend job: ${analyzed.backendJobId ?: "—"} (${analyzed.label})"
        analyzed.localPath != null -> "Link: ${analyzed.label}"
        else -> "Source: ${analyzed.label}"
    }

    private fun renderAnalysis() {
        val analyzed = analysis ?: return
        val mode = if (analyzed.suggestion.mode == FrameMode.SCENE) {
            "scene cuts"
        } else {
            "every ${analyzed.suggestion.intervalMs / 1000}s"
        }
        analysisView.text = "${analyzed.info.width}×${analyzed.info.height} · " +
            "${formatSeconds(analyzed.info.durationMs)} · ${analyzed.cuts.size} scene cuts\n" +
            "Suggested: $mode, up to ${analyzed.suggestion.maxFrames} frames at " +
            "${analyzed.suggestion.longEdgePx}px long edge"
        renderSource()
    }

    // ---- persistence -------------------------------------------------------

    private fun persistState() {
        val snapshot = mapOf(
            "choice" to choice?.let {
                mapOf("kind" to it.kind, "uri" to it.uri?.toString(), "url" to it.url)
            },
            "analysis" to analysis?.let {
                mapOf(
                    "kind" to it.kind,
                    "label" to it.label,
                    "fingerprint" to it.fingerprint,
                    "localPath" to it.localPath,
                    "backendJobId" to it.backendJobId,
                    "backendUrl" to it.backendUrl,
                    "info" to mapOf(
                        "durationMs" to it.info.durationMs,
                        "width" to it.info.width,
                        "height" to it.info.height,
                    ),
                    "cuts" to it.cuts,
                    "suggestion" to mapOf(
                        "mode" to it.suggestion.mode.name,
                        "maxFrames" to it.suggestion.maxFrames,
                        "intervalMs" to it.suggestion.intervalMs,
                        "longEdgePx" to it.suggestion.longEdgePx,
                    ),
                )
            },
            "job" to lastJob?.absolutePath,
            "summary" to stripSummary.text.toString(),
        )
        prefs.edit().putString(PREF_STATE, Json.encode(snapshot)).apply()
    }

    private fun restoreState() {
        val state = MiniJson.parse(prefs.getString(PREF_STATE, null) ?: return).asJsonMap() ?: return
        state["choice"].asJsonMap()?.let { map ->
            val kind = map["kind"].asJsonString() ?: return@let
            choice = Choice(
                kind = kind,
                uri = map["uri"].asJsonString()?.let { Uri.parse(it) },
                url = map["url"].asJsonString(),
            )
        }
        state["analysis"].asJsonMap()?.let { map ->
            val info = map["info"].asJsonMap()
            val suggestion = map["suggestion"].asJsonMap()
            analysis = Analysis(
                kind = map["kind"].asJsonString() ?: StripSource.KIND_FILE,
                label = map["label"].asJsonString().orEmpty(),
                fingerprint = map["fingerprint"].asJsonString().orEmpty(),
                localPath = map["localPath"].asJsonString(),
                backendJobId = map["backendJobId"].asJsonString(),
                backendUrl = map["backendUrl"].asJsonString(),
                info = VideoInfo(
                    durationMs = info?.get("durationMs").asJsonLong() ?: 0,
                    width = info?.get("width").asJsonInt() ?: 0,
                    height = info?.get("height").asJsonInt() ?: 0,
                ),
                cuts = map["cuts"].asJsonList()?.mapNotNull { it.asJsonLong() } ?: emptyList(),
                suggestion = PlanSettings(
                    mode = modeOf(suggestion?.get("mode").asJsonString()),
                    maxFrames = suggestion?.get("maxFrames").asJsonInt() ?: PlanSettings.DEFAULT_MAX_FRAMES,
                    intervalMs = suggestion?.get("intervalMs").asJsonLong() ?: PlanSettings.DEFAULT_INTERVAL_MS,
                    longEdgePx = suggestion?.get("longEdgePx").asJsonInt() ?: PlanSettings.DEFAULT_LONG_EDGE_PX,
                ),
            )
        }
        analysis?.let {
            applySuggestion(it.suggestion)
            renderAnalysis()
            extractButton.isEnabled = true
        }
        state["job"].asJsonString()?.let { path ->
            val dir = File(path)
            if (dir.isDirectory) {
                lastJob = dir
                shareButton.isEnabled = true
                showStrip(dir)
            }
        }
        state["summary"].asJsonString()?.takeIf { it.isNotBlank() }?.let { stripSummary.text = it }
        renderSource()
    }

    private fun modeOf(value: String?): FrameMode =
        runCatching { FrameMode.valueOf(value ?: "") }.getOrDefault(FrameMode.SCENE)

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
            stripRow.addView(
                ImageView(activity).apply {
                    layoutParams = LinearLayout.LayoutParams(width, height).apply { marginEnd = dp(6) }
                    scaleType = ImageView.ScaleType.CENTER_CROP
                    contentDescription = file.name
                },
            )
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
        backendField.setOnFocusChangeListener { _, hasFocus ->
            if (!hasFocus) prefs.edit().putString(PREF_BACKEND, backend()).apply()
        }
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
        const val PREF_STATE = "state"
        const val MAX_FRAMES = 200
        const val MAX_PREVIEW = 60
    }
}
