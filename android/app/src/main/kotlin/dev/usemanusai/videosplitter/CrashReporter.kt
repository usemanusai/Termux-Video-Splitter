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
            val abnormal = exits.firstOrNull {
                it.reason != ApplicationExitInfo.REASON_OTHER &&
                    it.reason != ApplicationExitInfo.REASON_USER_REQUESTED &&
                    it.reason != ApplicationExitInfo.REASON_USER_STOPPED
            } ?: return null
            val name = when (abnormal.reason) {
                ApplicationExitInfo.REASON_ANR -> "app not responding (ANR)"
                ApplicationExitInfo.REASON_CRASH -> "uncaught Java crash"
                ApplicationExitInfo.REASON_CRASH_NATIVE -> "NATIVE crash"
                ApplicationExitInfo.REASON_LOW_MEMORY -> "low-memory kill"
                ApplicationExitInfo.REASON_SIGNALED -> "killed by signal"
                ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE -> "killed for excessive resource usage"
                ApplicationExitInfo.REASON_INITIALIZATION_FAILURE -> "initialization failure"
                ApplicationExitInfo.REASON_FREEZER -> "frozen by the system"
                else -> "abnormal exit (reason ${abnormal.reason})"
            }
            val detail = abnormal.description?.take(160).orEmpty()
            return "Last app exit: $name${if (detail.isBlank()) "" else " — $detail"}"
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
