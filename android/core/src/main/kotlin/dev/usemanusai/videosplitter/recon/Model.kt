package dev.usemanusai.videosplitter.recon

/**
 * What a vision model read off one frame's pixels. The on-device OCR stays
 * the primary, always-available translation; the vision pass (optional,
 * user-configured endpoint) covers what OCR mangles: layouts, screenshots,
 * unstructured screens, and expanded panels whose text OCR fragments.
 */
data class VisionAnalysis(
    val harness: String? = null,
    val harnessName: String? = null,
    val summary: String? = null,
    val visibleText: String? = null,
    val elements: List<String> = emptyList(),
    val actions: List<String> = emptyList(),
    val thoughts: String? = null,
    val model: String? = null,
    val error: String? = null,
)

/** One screenshot kept in a session, with the OCR text read off it. */
data class FrameRecord(
    val id: String,
    val tMs: Long,
    /** "state" (the screen changed and settled) or "sample" (activity sample). */
    val frameClass: String,
    val file: String,
    val ocrText: String? = null,
    val dwellMs: Long = 0,
    val vision: VisionAnalysis? = null,
)

/** A recorded return: the screen came back to an already stored frame. */
data class ReturnRecord(val tMs: Long, val sameAsFrameId: String, val awayMs: Long)

/** A recorded touch or other interaction. */
data class TouchRecord(
    val tMs: Long,
    val gesture: String,
    val x: Float,
    val y: Float,
    val effect: String? = null,
)

/** The inputs the reconstructor works from: everything in the bundle, nothing else. */
data class SessionInput(
    val sessionId: String,
    /** Session-relative origin; all record times are offsets from it. */
    val startedMs: Long = 0,
    /** Wall-clock epoch of the session start, for absolute time fields. */
    val wallClockStartMs: Long = 0,
    val endedMs: Long,
    val endReason: String,
    val frames: List<FrameRecord>,
    val returns: List<ReturnRecord> = emptyList(),
    val touches: List<TouchRecord> = emptyList(),
    val deviceModel: String? = null,
    val screenWidth: Int = 0,
    val screenHeight: Int = 0,
)

/** A text line read off a frame, with its vertical position for layout reasoning. */
data class OcrLine(val text: String, val top: Float, val bottom: Float, val confidence: Float = 1f)
