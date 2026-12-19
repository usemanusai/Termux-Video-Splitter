package dev.usemanusai.videosplitter

import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.view.View
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.FrameLayout
import android.widget.ListView
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.FileProvider
import com.google.android.material.tabs.TabLayout
import java.io.File

/**
 * Two tabs: the screen-timeline recorder (start/stop, imports, sessions) and
 * the video-to-frames tab that turns a video into a horizontal filmstrip.
 */
class MainActivity : AppCompatActivity() {

    private lateinit var status: TextView
    private lateinit var sessionsList: ListView
    private lateinit var timelineView: View
    private lateinit var framesView: View
    private lateinit var framesPanel: FramesPanel

    private val stateReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            when (intent.action) {
                CaptureService.ACTION_STATUS, ImportService.ACTION_STATUS -> {
                    intent.getStringExtra(CaptureService.EXTRA_STATUS)?.let { status.text = it }
                }
                CaptureService.ACTION_BUNDLE_WRITTEN, ImportService.ACTION_BUNDLE_WRITTEN -> {
                    intent.getStringExtra(CaptureService.EXTRA_STATUS)?.let { status.text = it }
                    refreshSessions()
                }
                FramesService.ACTION_STATUS -> framesPanel.onStatus(
                    intent.getStringExtra(FramesService.EXTRA_STATUS).orEmpty(),
                )
                FramesService.ACTION_ANALYZED -> framesPanel.onAnalyzed(intent)
                FramesService.ACTION_EXPORTED -> framesPanel.onExported(intent)
                FramesService.ACTION_FAILED -> framesPanel.onFailed(intent)
                FramesService.ACTION_CANCELLED -> framesPanel.onCancelled()
            }
        }
    }

    private val importVideoPicker = registerForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.OpenDocument(),
    ) { uri: Uri? -> uri?.let { launchImport(ImportService.ACTION_IMPORT_VIDEO, it, persist = false) } }

    private val importFolderPicker = registerForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.OpenDocumentTree(),
    ) { uri: Uri? -> uri?.let { launchImport(ImportService.ACTION_IMPORT_FOLDER, it, persist = true) } }

    private val framesVideoPicker = registerForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.OpenDocument(),
    ) { uri: Uri? -> uri?.let { framesPanel.onVideoPicked(it) } }

    private fun launchImport(action: String, uri: Uri, persist: Boolean) {
        if (persist) {
            contentResolver.takePersistableUriPermission(
                uri, Intent.FLAG_GRANT_READ_URI_PERMISSION,
            )
        }
        val intent = Intent(this, ImportService::class.java)
            .setAction(action)
            .putExtra(ImportService.EXTRA_URI, uri)
        if (Build.VERSION.SDK_INT >= 26) startForegroundService(intent) else startService(intent)
        status.text = "Import started…"
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        CrashReporter.install(this)

        val tabs = findViewById<TabLayout>(R.id.tabs)
        val container = findViewById<FrameLayout>(R.id.tab_content)
        timelineView = layoutInflater.inflate(R.layout.tab_timeline, container, false)
        framesView = layoutInflater.inflate(R.layout.tab_frames, container, false)
        container.addView(timelineView)
        container.addView(framesView)
        framesView.visibility = View.GONE

        status = timelineView.findViewById(R.id.status)
        sessionsList = timelineView.findViewById(R.id.sessions)

        tabs.addTab(tabs.newTab().setText(R.string.tab_timeline))
        tabs.addTab(tabs.newTab().setText(R.string.tab_frames))
        tabs.addOnTabSelectedListener(object : TabLayout.OnTabSelectedListener {
            override fun onTabSelected(tab: TabLayout.Tab) = showTab(tab.position)

            override fun onTabUnselected(tab: TabLayout.Tab) = Unit

            override fun onTabReselected(tab: TabLayout.Tab) = Unit
        })

        framesPanel = FramesPanel(this, framesView).also { panel ->
            panel.pickVideo = { framesVideoPicker.launch(arrayOf("video/*")) }
            panel.bind()
        }

        timelineView.findViewById<Button>(R.id.start).setOnClickListener { startCapture() }
        timelineView.findViewById<Button>(R.id.stop).setOnClickListener {
            startService(Intent(this, CaptureService::class.java).setAction(CaptureService.ACTION_STOP))
        }

        timelineView.findViewById<Button>(R.id.import_video).setOnClickListener {
            importVideoPicker.launch(arrayOf("video/*"))
        }

        timelineView.findViewById<Button>(R.id.import_folder).setOnClickListener {
            importFolderPicker.launch(null)
        }

        timelineView.findViewById<Button>(R.id.vision_settings).setOnClickListener {
            startActivity(Intent(this, VisionSettingsActivity::class.java))
        }

        timelineView.findViewById<Button>(R.id.touch_log_settings).setOnClickListener {
            startActivity(Intent(android.provider.Settings.ACTION_ACCESSIBILITY_SETTINGS))
        }

        sessionsList.setOnItemClickListener { _, _, position, _ ->
            val file = sessions()[position]
            shareBundle(file)
        }
        refreshSessions()

        registerReceiver(stateReceiver, IntentFilter().apply {
            addAction(CaptureService.ACTION_STATUS)
            addAction(CaptureService.ACTION_BUNDLE_WRITTEN)
            addAction(ImportService.ACTION_STATUS)
            addAction(ImportService.ACTION_BUNDLE_WRITTEN)
            addAction(FramesService.ACTION_STATUS)
            addAction(FramesService.ACTION_ANALYZED)
            addAction(FramesService.ACTION_EXPORTED)
            addAction(FramesService.ACTION_FAILED)
            addAction(FramesService.ACTION_CANCELLED)
        }, if (Build.VERSION.SDK_INT >= 33) Context.RECEIVER_NOT_EXPORTED else 0)
    }

    private fun showTab(position: Int) {
        timelineView.visibility = if (position == 0) View.VISIBLE else View.GONE
        framesView.visibility = if (position == 1) View.VISIBLE else View.GONE
    }

    override fun onResume() {
        super.onResume()
        val lastCrash = CrashReporter.lastExitSummary(this)
        // The persisted status covers both processes (capture and import) and
        // is newer than this process's in-memory capture status.
        val persisted = StatusStore.read(this)
        status.text = when {
            lastCrash != null -> lastCrash
            persisted != null -> persisted
            CaptureService.lastStatus != null -> CaptureService.lastStatus
            else -> status.text
        }
        refreshSessions()
    }

    override fun onDestroy() {
        unregisterReceiver(stateReceiver)
        super.onDestroy()
    }

    private fun startCapture() {
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) !=
            android.content.pm.PackageManager.PERMISSION_GRANTED
        ) {
            requestPermissions(arrayOf(android.Manifest.permission.POST_NOTIFICATIONS), 2)
            return
        }
        val manager = getSystemService(android.media.projection.MediaProjectionManager::class.java)
        @Suppress("DEPRECATION")
        startActivityForResult(manager.createScreenCaptureIntent(), REQUEST_CAPTURE)
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode == REQUEST_CAPTURE && resultCode == Activity.RESULT_OK && data != null) {
            val intent = Intent(this, CaptureService::class.java)
                .setAction(CaptureService.ACTION_START)
                .putExtra(CaptureService.EXTRA_RESULT_CODE, resultCode)
                .putExtra(CaptureService.EXTRA_RESULT_DATA, data)
            if (Build.VERSION.SDK_INT >= 26) startForegroundService(intent) else startService(intent)
        }
    }

    private fun sessionsDir(): File = getExternalFilesDir(null)?.resolve("sessions")?.apply { mkdirs() }
        ?: File(filesDir, "sessions").apply { mkdirs() }

    private fun sessions(): List<File> =
        sessionsDir().listFiles { f -> f.isDirectory }?.sortedByDescending { it.name } ?: emptyList()

    private fun refreshSessions() {
        val items = sessions().map { dir ->
            val frames = dir.resolve("frames").listFiles()?.size ?: 0
            val finalizing = dir.resolve("TIMELINE.md").exists() || dir.resolve("manifest.json").exists() ||
                ImportTracker.isRunning(this)
            val state = when {
                dir.resolve("RECONSTRUCTION.md").exists() -> " ✓ reconstructed"
                frames > 0 && finalizing -> " — translating… (OCR/vision still running)"
                frames > 0 -> " — frames kept, reconstruction missing (interrupted)"
                dir.resolve("IMPORT-LOG.txt").exists() -> " ✗ no frames — see IMPORT-LOG.txt"
                else -> ""
            }
            val importNote = if (frames == 0 && dir.resolve("IMPORT-LOG.txt").exists()) "" else " — $frames frames"
            "${dir.name}$importNote$state"
        }
        sessionsList.adapter = ArrayAdapter(this, android.R.layout.simple_list_item_1, items)
    }

    private fun shareBundle(dir: File) {
        val exportDir = File(cacheDir, "exports").apply { mkdirs() }
        val zip = File(exportDir, "${dir.name}.zip")
        ZipUtil.zipDirectory(dir, zip)
        val uri: Uri = FileProvider.getUriForFile(this, "$packageName.files", zip)
        val send = Intent(Intent.ACTION_SEND).apply {
            type = "application/zip"
            putExtra(Intent.EXTRA_STREAM, uri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }
        startActivity(Intent.createChooser(send, "Share session bundle"))
    }

    private companion object {
        const val REQUEST_CAPTURE = 1
    }
}
