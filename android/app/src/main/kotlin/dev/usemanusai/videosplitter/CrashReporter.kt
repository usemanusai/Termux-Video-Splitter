package dev.usemanusai.videosplitter

import android.app.Activity
import android.app.ActivityManager
import android.app.ApplicationExitInfo
import android.os.Build
import java.io.File
import java.io.PrintWriter
import java.io.StringWriter

/**
 * Self-diagnosis for crashes the user can't easily report: a process-wide
 * uncaught-exception handler writes Java crashes to a file, and on Android
 * 11+ the system's own exit-reason record (which covers native crashes too)
 * is surfaced in the app's status line on the next launch.
 */
object CrashReporter {

    fun crashFile(context: android.content.Context): File =
        (context.getExternalFilesDir(null) ?: context.filesDir).resolve("crash-last.txt")

    /** Installs the handler in whichever process calls it (UI or ":import"). */
    fun install(context: android.content.Context) {
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        if (previous is RecordingHandler) return
        Thread.setDefaultUncaughtExceptionHandler(RecordingHandler(previous, crashFile(context)))
    }

    /** One-line summary of the previous crash or abnormal exit, if any. */
    fun lastExitSummary(activity: Activity): String? {
        val crash = crashFile(activity)
        if (crash.exists()) {
            val text = runCatching { crash.readText() }.getOrDefault("")
            val first = text.lineSequence().firstOrNull { it.isNotBlank() }
            if (first != null) return "Last crash (Java): ${first.take(180)}"
        }
        if (Build.VERSION.SDK_INT >= 30) {
            val am = activity.getSystemService(ActivityManager::class.java) ?: return null
            val exits = runCatching { am.getHistoricalProcessExitReasons(activity.packageName, 0, 5) }
                .getOrDefault(emptyList())
            // Distinguish the UI process from the isolated import worker: a
            // worker crash after the bundle is written must not look like the
            // app crashing.
            val abnormalAll = exits.filter { !isBenign(it) }
            val abnormal = abnormalAll.firstOrNull { it.processName == activity.packageName }
            if (abnormal == null) {
                val worker = abnormalAll.firstOrNull { it.processName?.endsWith(":import") == true }
                if (worker == null) return null
                if (alreadyShown(activity, worker.timestamp)) return null
                rememberShown(activity, worker.timestamp)
                val label = describe(worker.reason)
                return "Import worker stopped ($label) — the app itself was unaffected; sessions already written are intact"
            }
            if (alreadyShown(activity, abnormal.timestamp)) return null
            rememberShown(activity, abnormal.timestamp)
            val name = describe(abnormal.reason)
            val detail = abnormal.description?.take(160).orEmpty()
            return "Last app crash: $name${if (detail.isBlank()) "" else " — $detail"}"
        }
        return null
    }

    /**
     * Exits that are not crashes: the user stopped the app, or the package was
     * replaced/uninstalled under it (which is exactly what installing an
     * update does). Reporting those as crashes is noise.
     */
    private fun isBenign(info: ApplicationExitInfo): Boolean = when (info.reason) {
        ApplicationExitInfo.REASON_USER_REQUESTED,
        ApplicationExitInfo.REASON_USER_STOPPED,
        ApplicationExitInfo.REASON_EXIT_SELF,
        ApplicationExitInfo.REASON_PACKAGE_STATE_CHANGE,
        ApplicationExitInfo.REASON_PACKAGE_UPDATED,
        -> true
        else -> false
    }

    private fun describe(reason: Int): String = when (reason) {
        ApplicationExitInfo.REASON_ANR -> "app not responding (ANR)"
        ApplicationExitInfo.REASON_CRASH -> "uncaught Java crash"
        ApplicationExitInfo.REASON_CRASH_NATIVE -> "native crash"
        ApplicationExitInfo.REASON_LOW_MEMORY -> "low-memory kill"
        ApplicationExitInfo.REASON_SIGNALED -> "killed by signal"
        ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE -> "killed for excessive resource usage"
        ApplicationExitInfo.REASON_INITIALIZATION_FAILURE -> "initialization failure"
        ApplicationExitInfo.REASON_FREEZER -> "frozen by the system"
        else -> "abnormal exit (reason $reason)"
    }

    // A crash is reported once, then the banner clears: a permanent alarm
    // trains the user to ignore it.
    private fun alreadyShown(context: android.content.Context, timestamp: Long): Boolean =
        try {
            context.filesDir.resolve("exit-shown.txt").takeIf { it.exists() }?.readText()?.trim() == timestamp.toString()
        } catch (_: Throwable) {
            false
        }

    private fun rememberShown(context: android.content.Context, timestamp: Long) {
        try {
            context.filesDir.resolve("exit-shown.txt").writeText(timestamp.toString())
        } catch (_: Throwable) {
        }
    }

    private class RecordingHandler(
        private val previous: Thread.UncaughtExceptionHandler?,
        private val file: File,
    ) : Thread.UncaughtExceptionHandler {
        override fun uncaughtException(thread: Thread, error: Throwable) {
            try {
                val stack = StringWriter().also { error.printStackTrace(PrintWriter(it)) }.toString()
                file.writeText(
                    "time: ${System.currentTimeMillis()}\nthread: ${thread.name}\n${error.javaClass.name}: ${error.message}\n${stack}\n",
                )
            } catch (_: Throwable) {
            }
            previous?.uncaughtException(thread, error)
        }
    }
}
