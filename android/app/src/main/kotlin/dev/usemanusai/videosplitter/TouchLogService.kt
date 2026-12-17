package dev.usemanusai.videosplitter

import android.accessibilityservice.AccessibilityService
import android.view.accessibility.AccessibilityEvent

/**
 * Marks touch activity for the running session using only *observational*
 * accessibility events: the service never requests raw touchscreen motion
 * events, because Android consumes events delivered to an accessibility
 * service — which would break touch input for the whole device. What this
 * provides is honest touch-interaction timestamps without coordinates; the
 * bundle's touch records note that coordinates are unknown.
 *
 * The user enables this once in the system accessibility settings; turning
 * it off at any point stops the markers and restores nothing to fix, since
 * no input path is ever intercepted.
 */
class TouchLogService : AccessibilityService() {

    override fun onServiceConnected() {
        super.onServiceConnected()
        // Deliberately no setMotionEventSources(): raw touchscreen events
        // delivered here are consumed by the service and never reach apps.
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        when (event?.eventType) {
            AccessibilityEvent.TYPE_TOUCH_INTERACTION_START ->
                TouchSink.record(System.currentTimeMillis(), "touch_start", null, null)
            AccessibilityEvent.TYPE_TOUCH_INTERACTION_END ->
                TouchSink.record(System.currentTimeMillis(), "touch_end", null, null)
            AccessibilityEvent.TYPE_VIEW_CLICKED ->
                TouchSink.record(System.currentTimeMillis(), "tap", null, null)
        }
    }

    override fun onInterrupt() = Unit
}
