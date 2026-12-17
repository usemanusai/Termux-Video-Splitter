package dev.usemanusai.videosplitter

import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

object SessionIds {
    /** Session id in the same shape the Termux recorder uses. */
    fun newId(): String = SimpleDateFormat("yyyyMMdd-HHmmss", Locale.US).format(Date())
}
