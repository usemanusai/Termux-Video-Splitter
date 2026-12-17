package dev.usemanusai.videosplitter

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
