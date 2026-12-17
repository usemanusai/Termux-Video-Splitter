package dev.usemanusai.videosplitter

import android.accessibilityservice.AccessibilityService
import android.hardware.input.InputManager
import android.os.Build
import android.view.InputDevice
import android.view.MotionEvent
import android.view.accessibility.AccessibilityEvent

/**
 * Logs touches for the running session. Enabled once by the user in the
 * system accessibility settings; events flow through [TouchSink] into the
 * capture service's poll loop, so the bundle's touch stream works without
 * ADB or root.
 *
 * On Android 14+ real touchscreen motion events are received with raw
 * coordinates (no touch exploration, no interference). On older versions the
 * service falls back to view-click events, which carry the fact of a tap but
 * not always usable coordinates.
 */
class TouchLogService : AccessibilityService() {

    override fun onServiceConnected() {
        super.onServiceConnected()
        if (Build.VERSION.SDK_INT >= 34) {
            serviceInfo = serviceInfo.apply {
                setMotionEventSources(InputDevice.SOURCE_TOUCHSCREEN)
            }
        }
    }

    override fun onMotionEvent(event: MotionEvent) {
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> TouchSink.record(System.currentTimeMillis(), "touch_down", event.rawX, event.rawY)
            MotionEvent.ACTION_UP -> TouchSink.record(System.currentTimeMillis(), "touch_up", event.rawX, event.rawY)
        }
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        if (Build.VERSION.SDK_INT >= 34) return // motion events cover this
        if (event?.eventType == AccessibilityEvent.TYPE_VIEW_CLICKED) {
            TouchSink.record(System.currentTimeMillis(), "tap", null, null)
        }
    }

    override fun onInterrupt() = Unit
}

/** In-memory hand-off from the accessibility service to the capture poller. */
object TouchSink {
    data class Event(val tMs: Long, val gesture: String, val x: Float?, val y: Float?)

    private val queue = java.util.concurrent.ConcurrentLinkedQueue<Event>()

    fun record(tMs: Long, gesture: String, x: Float?, y: Float?) {
        queue.add(Event(tMs, gesture, x, y))
        while (queue.size > 512) queue.poll()
    }

    fun drain(): List<Event> {
        val out = mutableListOf<Event>()
        while (true) {
            val event = queue.poll() ?: break
            out += event
            if (out.size >= 128) break
        }
        return out
    }
}
