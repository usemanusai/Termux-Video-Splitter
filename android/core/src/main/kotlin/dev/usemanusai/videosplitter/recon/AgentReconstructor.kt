package dev.usemanusai.videosplitter.recon

/**
 * Turns a session's frames, returns, touches and OCR text into a full
 * reconstruction of the agentic AI session that played out on screen: which
 * harness ran, the workflow steps, the tools invoked, the thinking spans, and
 * a screenshot-by-screenshot translation of the whole session.
 *
 * The reconstruction is mechanical and honest: every event points at the
 * frame whose pixels it was read from, and anything that could not be
 * determined is recorded as unknown rather than guessed.
 */
class AgentReconstructor {

    data class HarnessVerdict(
        val harness: HarnessSignature,
        val confidence: String,
        val score: Int,
        val evidenceFrameIds: List<String>,
        val firstSeenMs: Long,
        val lastSeenMs: Long,
        val framesSeen: Int,
    )

    data class WorkflowStep(
        val index: Int,
        val startMs: Long,
        val endMs: Long,
        val startFrameId: String,
        val endFrameId: String,
        val harnessId: String?,
        val summary: String,
        val frameIds: List<String>,
    )

    data class Result(
        val harnesses: List<HarnessVerdict>,
        val primary: HarnessVerdict?,
        val steps: List<WorkflowStep>,
        val signals: SignalExtractor.Signals,
        val toolCounts: List<Pair<String, Int>>,
        val translatedFrames: Int,
        val untranslatedFrames: Int,
        val unknowns: List<String>,
    )

    private data class Attribution(val frame: FrameRecord, val scored: Pair<HarnessSignature, Int>?)

    fun reconstruct(session: SessionInput): Result {
        // Per-frame harness attribution: the stronger of OCR and vision.
        val attributed = session.frames.map { frame ->
            val ocrScored = HarnessRegistry.score(frame.ocrText)
            val visionScored = HarnessRegistry.scoreVision(frame.vision)
            val scored = when {
                ocrScored == null -> visionScored
                visionScored == null -> ocrScored
                visionScored.second > ocrScored.second -> visionScored
                else -> ocrScored
            }
            Attribution(frame, scored)
        }

        // Aggregate into harness verdicts ordered by total evidence.
        data class Accumulator(
            val harness: HarnessSignature,
            val evidence: MutableList<String> = mutableListOf(),
            var score: Int = 0,
            var first: Long = Long.MAX_VALUE,
            var last: Long = 0,
        )

        val acc = linkedMapOf<String, Accumulator>()
        for (a in attributed) {
            val (harness, score) = a.scored ?: continue
            val bucket = acc.getOrPut(harness.id) { Accumulator(harness) }
            bucket.score += score
            bucket.evidence += a.frame.id
            bucket.first = minOf(bucket.first, a.frame.tMs)
            bucket.last = maxOf(bucket.last, a.frame.tMs)
        }
        val verdicts = acc.values.map {
            HarnessVerdict(
                harness = it.harness,
                confidence = when {
                    it.score >= 12 -> "high"
                    it.score >= 5 -> "medium"
                    else -> "low"
                },
                score = it.score,
                evidenceFrameIds = it.evidence,
                firstSeenMs = it.first,
                lastSeenMs = it.last,
                framesSeen = it.evidence.size,
            )
        }.sortedByDescending { it.score }
        val primary = verdicts.firstOrNull { it.confidence != "low" } ?: verdicts.firstOrNull()

        // Workflow steps: a new step starts when the harness attribution
        // changes, when the screen returns to an earlier state, or after a
        // long stillness gap.
        val steps = mutableListOf<WorkflowStep>()
        var currentFrames = mutableListOf<Attribution>()
        var currentHarness: String? = null

        fun flush(endMs: Long) {
            if (currentFrames.isEmpty()) return
            val index = steps.size + 1
            val harnessId = currentHarness
            val summary = stepSummary(currentFrames, harnessId)
            steps += WorkflowStep(
                index = index,
                startMs = currentFrames.first().frame.tMs,
                endMs = endMs,
                startFrameId = currentFrames.first().frame.id,
                endFrameId = currentFrames.last().frame.id,
                harnessId = harnessId,
                summary = summary,
                frameIds = currentFrames.map { it.frame.id },
            )
            currentFrames = mutableListOf()
        }

        var previousTMs = session.startedMs
        for (a in attributed) {
            val gap = a.frame.tMs - previousTMs
            val harnessId = a.scored?.first?.id
            if (gap > stepBreakMs || (currentHarness != null && harnessId != null && harnessId != currentHarness)) {
                flush(a.frame.tMs - gap.coerceAtMost(stepBreakMs / 2))
                currentHarness = null
            }
            if (currentHarness == null) currentHarness = harnessId
            currentFrames += a
            previousTMs = a.frame.tMs
        }
        flush(session.endedMs)

        val signals = SignalExtractor.extract(session.frames)
        val toolCounts = signals.toolCalls
            .groupingBy { it.tool }
            .eachCount()
            .entries
            .sortedByDescending { it.value }
            .map { it.key to it.value }

        val states = session.frames.filter { it.frameClass == "state" }
        val translatedFrames = states.count {
            !it.ocrText.isNullOrBlank() || (it.vision != null && it.vision.error == null)
        }
        val untranslatedFrames = states.size - translatedFrames

        val unknowns = mutableListOf<String>()
        if (primary == null) unknowns += "No harness could be identified from the OCR text or vision analysis of any stored frame."
        val untranslated = states.count {
            it.ocrText.isNullOrBlank() && (it.vision == null || it.vision.error != null)
        }
        if (untranslated > 0) {
            unknowns += "$untranslated of ${states.size} state frames have neither OCR text nor a vision translation; their pixels were kept but not translated."
        }
        val visionFailed = states.count { it.vision?.error != null }
        if (visionFailed > 0) {
            unknowns += "$visionFailed state frames failed their vision analysis and fell back to OCR only."
        }
        if (signals.thinking.isEmpty() && primary != null) {
            unknowns += "No thinking indicator was visible in any translated frame; thoughts could not be captured."
        }
        if (session.touches.isEmpty()) {
            unknowns += "No touches were recorded; actions are inferred only from screen changes."
        }

        return Result(
            harnesses = verdicts,
            primary = primary,
            steps = steps,
            signals = signals,
            toolCounts = toolCounts,
            translatedFrames = translatedFrames,
            untranslatedFrames = untranslatedFrames,
            unknowns = unknowns,
        )
    }

    private fun stepSummary(frames: List<Attribution>, harnessId: String?): String {
        val first = frames.first().frame
        val text = first.ocrText?.lines()?.map { it.trim() }?.firstOrNull { it.length >= 12 }
        val base = text?.take(100) ?: "screen activity across ${frames.size} frames"
        val harnessPart = if (harnessId != null) " in $harnessId" else ""
        return "From ${first.id}$harnessPart: $base"
    }

    private companion object {
        /** A gap longer than this between kept frames starts a new step. */
        const val stepBreakMs = 120_000L
    }
}
