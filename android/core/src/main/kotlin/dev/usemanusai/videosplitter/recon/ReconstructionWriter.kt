package dev.usemanusai.videosplitter.recon

import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter

private operator fun StringBuilder.plusAssign(value: String) {
    append(value)
}

/** Formats timestamps the way the session bundles do. */
object Times {
    private val iso = DateTimeFormatter.ofPattern("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'").withZone(ZoneOffset.UTC)

    fun iso(ms: Long): String = iso.format(Instant.ofEpochMilli(ms))

    fun offset(ms: Long, startedMs: Long): String = "+%.3f s".format((ms - startedMs) / 1000.0)
}

/**
 * Writes the reconstruction outputs of a session:
 *
 *  - `agent_trace.jsonl` — one JSON object per reconstructed event
 *  - `RECONSTRUCTION.md` — the harness verdict, workflow, tools, thinking
 *  - `TRANSLATION.md` — the index of the screenshot-by-screenshot translation
 *  - `translation/<frame id>.md` — the full per-frame translation
 */
object ReconstructionWriter {

    fun agentTraceJsonl(session: SessionInput, result: AgentReconstructor.Result): String {
        val lines = mutableListOf<String>()

        // t_ms stays relative to the session start; the wall-clock `time`
        // field adds the session's absolute origin so events carry the real
        // recording date.
        fun event(type: String, tMs: Long, frameId: String?, fields: Map<String, Any?>) {
            val map = linkedMapOf<String, Any?>(
                "type" to type,
                "t_ms" to tMs,
                "time" to Times.iso(session.wallClockStartMs + tMs),
            )
            if (frameId != null) map["frame"] = frameId
            map.putAll(fields)
            lines += Json.encode(map)
        }

        val primary = result.primary
        event(
            "harness_verdict", primary?.firstSeenMs ?: session.startedMs, primary?.evidenceFrameIds?.firstOrNull(),
            mapOf(
                "harness" to (primary?.harness?.id ?: "unknown"),
                "harness_name" to (primary?.harness?.name ?: "unknown"),
                "confidence" to (primary?.confidence ?: "none"),
                "score" to (primary?.score ?: 0),
                "evidence_frames" to primary?.evidenceFrameIds,
            ),
        )
        for (verdict in result.harnesses.filter { it !== primary }) {
            event(
                "harness_seen", verdict.firstSeenMs, verdict.evidenceFrameIds.firstOrNull(),
                mapOf(
                    "harness" to verdict.harness.id,
                    "harness_name" to verdict.harness.name,
                    "confidence" to verdict.confidence,
                    "score" to verdict.score,
                    "evidence_frames" to verdict.evidenceFrameIds,
                ),
            )
        }
        for (step in result.steps) {
            event(
                "workflow_step", step.startMs, step.startFrameId,
                mapOf(
                    "step" to step.index,
                    "end_ms" to step.endMs,
                    "end_frame" to step.endFrameId,
                    "harness" to step.harnessId,
                    "summary" to step.summary,
                    "frames" to step.frameIds,
                ),
            )
        }
        for (prompt in result.signals.prompts) {
            event(
                "user_prompt", prompt.tMs, prompt.frameId,
                mapOf("text" to prompt.text),
            )
        }
        for (span in result.signals.thinking) {
            event(
                "thinking", span.tMs, span.frameId,
                mapOf("indicator" to span.indicator, "excerpt" to span.excerpt),
            )
        }
        for (call in result.signals.toolCalls) {
            event(
                "tool_call", call.tMs, call.frameId,
                mapOf("tool" to call.tool, "command" to call.command),
            )
        }
        for (unknown in result.unknowns) {
            event("unknown", session.endedMs, null, mapOf("note" to unknown))
        }
        return lines.joinToString("\n", postfix = if (lines.isEmpty()) "" else "\n")
    }

    fun reconstructionMarkdown(session: SessionInput, result: AgentReconstructor.Result): String {
        val primary = result.primary
        val out = StringBuilder()
        out += "# Agent session reconstruction: ${session.sessionId}\n"
        out += "\n"
        out += "Reconstructed entirely from the screenshots this session kept: every claim below "
        out += "points at a frame in this bundle, and nothing depends on the original device, the "
        out += "recording, or this app.\n"
        out += "\n"
        out += "## Facts\n"
        out += "\n"
        out += "- Duration: ${(session.endedMs - session.startedMs) / 1000.0} s, ${session.frames.size} screenshots kept\n"
        out += "- End: ${session.endReason}\n"
        if (session.deviceModel != null) {
            out += "- Device: ${session.deviceModel}, screen ${session.screenWidth}x${session.screenHeight}\n"
        }
        val visionFrames = session.frames.count { it.frameClass == "state" && it.vision != null && it.vision.error == null }
        if (visionFrames > 0) {
            out += "- Vision: $visionFrames of ${session.frames.count { it.frameClass == "state" }} state frames also passed through a vision model for full translation\n"
        }
        out += "- Translated: ${result.translatedFrames} of ${result.translatedFrames + result.untranslatedFrames} state frames have OCR text or a vision translation\n"
        out += "\n"

        out += "## Harness\n"
        out += "\n"
        if (primary == null) {
            out += "No agentic AI harness could be identified from the OCR text. The frames are still "
            out += "fully translated below; add the harness by reading them.\n"
        } else {
            out += "**${primary.harness.name}** — confidence ${primary.confidence} (score ${primary.score}, "
            out += "${primary.framesSeen} frames with evidence).\n"
            out += "\n"
            out += "Evidence: ${primary.evidenceFrameIds.take(8).joinToString(", ") { "`${it}`" }}"
            out += if (primary.evidenceFrameIds.size > 8) " and ${primary.evidenceFrameIds.size - 8} more.\n" else ".\n"
        }
        if (result.harnesses.size > 1) {
            out += "\nOther harness signatures seen on screen:\n"
            out += "\n"
            for (v in result.harnesses.filter { it !== primary }) {
                out += "- ${v.harness.name} (confidence ${v.confidence}, ${v.framesSeen} frames)\n"
            }
        }
        out += "\n"

        out += "## Workflow\n"
        out += "\n"
        if (result.steps.isEmpty()) {
            out += "No screen states were kept, so no workflow could be reconstructed.\n"
        } else {
            for (step in result.steps) {
                out += "${step.index}. **${Times.offset(step.startMs, session.startedMs)} → " +
                    "${Times.offset(step.endMs, session.startedMs)}**"
                if (step.harnessId != null) out += " (${step.harnessId})"
                out += " — ${step.summary}\n"
            }
        }
        out += "\n"

        out += "## Tools used\n"
        out += "\n"
        if (result.toolCounts.isEmpty()) {
            out += "No tool or command invocations were visible in the translated frames.\n"
        } else {
            out += "| Tool | Invocations seen |\n|---|---|\n"
            for ((tool, count) in result.toolCounts) out += "| `$tool` | $count |\n"
            out += "\n"
            out += "Every invocation, in order:\n"
            out += "\n"
            for (call in result.signals.toolCalls) {
                out += "- ${Times.offset(call.tMs, session.startedMs)} `${call.frameId}` — "
                out += "`${call.command.take(160)}`\n"
            }
        }
        out += "\n"

        out += "## Thinking and thoughts\n"
        out += "\n"
        if (result.signals.thinking.isEmpty()) {
            out += "No thinking indicator appeared in any translated frame.\n"
        } else {
            for (span in result.signals.thinking) {
                out += "- ${Times.offset(span.tMs, session.startedMs)} `${span.frameId}` — "
                out += "\"${span.indicator}\""
                if (span.excerpt.isNotBlank()) out += ": “${span.excerpt}”"
                out += "\n"
            }
        }
        out += "\n"

        out += "## Prompts sent by the user\n"
        out += "\n"
        if (result.signals.prompts.isEmpty()) {
            out += "No user prompt was visible in the translated frames.\n"
        } else {
            for (prompt in result.signals.prompts) {
                out += "- ${Times.offset(prompt.tMs, session.startedMs)} `${prompt.frameId}` — “${prompt.text.take(200)}”\n"
            }
        }
        out += "\n"

        // Conversation timeline: prompts paired with what followed.
        val turns = ConversationBuilder.build(session, result.signals)
        out += "## Conversation\n"
        out += "\n"
        if (turns.isEmpty()) {
            out += "No user prompt was visible in the translated frames.\n"
        } else {
            for (turn in turns) {
                out += "${turn.index}. At ${Times.offset(turn.startMs, session.startedMs)} (`${turn.promptFrameId}`): “${turn.prompt.take(200)}”\n"
                out += "   - ${turn.frameIds.size} frames, ${turn.toolCalls.size} tool calls, ${turn.thinkingCount} thinking spans until ${Times.offset(turn.endMs, session.startedMs)}\n"
            }
            out += "\n"
            out += "Machine-readable form: `conversation.jsonl` in this bundle.\n"
        }
        out += "\n"

        // Workflow graph: states and returns as a mermaid flowchart.
        WorkflowGraph.mermaid(session)?.let { graph ->
            out += "## Workflow graph\n"
            out += "\n"
            out += "```mermaid\n$graph```\n"
            out += "\n"
        }

        out += "## What could not be determined\n"
        out += "\n"
        if (result.unknowns.isEmpty()) {
            out += "Nothing: every check this reconstruction makes produced a result.\n"
        } else {
            for (unknown in result.unknowns) out += "- $unknown\n"
        }
        out += "\n"
        return out.toString()
    }

    fun translationMarkdown(session: SessionInput, result: AgentReconstructor.Result): String {
        val out = StringBuilder()
        out += "# Translation: ${session.sessionId}\n"
        out += "\n"
        out += "Screenshot-by-screenshot translation of the session. One file per state frame under "
        out += "`translation/`, holding everything that could be read off that frame's pixels.\n"
        out += "\n"
        out += "| Frame | At | Class | Text read |\n|---|---|---|---|\n"
        for (frame in session.frames) {
            val text = frame.ocrText?.lines()?.firstOrNull { it.isNotBlank() }?.take(80) ?: "(no text read)"
            out += "| `${frame.id}` | ${Times.offset(frame.tMs, session.startedMs)} | ${frame.frameClass} | $text |\n"
        }
        out += "\n"
        return out.toString()
    }

    fun frameTranslation(session: SessionInput, frame: FrameRecord, result: AgentReconstructor.Result): String {
        val out = StringBuilder()
        val attributed = HarnessRegistry.score(frame.ocrText)
        out += "# ${frame.id} — ${Times.offset(frame.tMs, session.startedMs)}\n"
        out += "\n"
        out += "- File: `${frame.file}`\n"
        out += "- Class: ${frame.frameClass}\n"
        if (frame.dwellMs > 0) out += "- Stayed on screen: ${frame.dwellMs / 1000.0} s\n"
        out += "- Harness on screen: ${attributed?.first?.name ?: "none identified"}\n"
        out += "\n"
        val vision = frame.vision
        if (vision != null && vision.error == null) {
            out += "## Vision translation (${vision.model ?: "vision model"})\n"
            out += "\n"
            if (!vision.summary.isNullOrBlank()) out += "${vision.summary}\n"
            out += "\n"
            if (vision.elements.isNotEmpty()) {
                out += "Notable on-screen elements: ${vision.elements.joinToString("; ")}\n"
                out += "\n"
            }
            if (vision.actions.isNotEmpty()) {
                out += "Actions visible or offered: ${vision.actions.joinToString("; ")}\n"
                out += "\n"
            }
            if (!vision.thoughts.isNullOrBlank()) {
                out += "### Expanded thinking captured on this frame\n"
                out += "\n"
                out += "> ${vision.thoughts.take(1200)}\n"
                out += "\n"
            }
        }
        if (vision?.error != null) {
            out += "## Vision translation failed\n"
            out += "\n"
            out += "${vision.error} — this frame fell back to OCR only.\n"
            out += "\n"
        }
        val calls = result.signals.toolCalls.filter { it.frameId == frame.id }
        if (calls.isNotEmpty()) {
            out += "## Tool and command activity\n"
            out += "\n"
            for (call in calls) out += "- `${call.command.take(200)}`\n"
            out += "\n"
        }
        val thinking = result.signals.thinking.filter { it.frameId == frame.id }
        if (thinking.isNotEmpty()) {
            out += "## Thinking indicators\n"
            out += "\n"
            for (span in thinking) out += "- ${span.indicator}\n"
            out += "\n"
        }
        val prompt = result.signals.prompts.firstOrNull { it.frameId == frame.id }
        if (prompt != null) {
            out += "## User prompt\n"
            out += "\n"
            out += "> ${prompt.text}\n"
            out += "\n"
        }
        out += "## Full text read off the screen\n"
        out += "\n"
        val text = frame.ocrText?.trim().orEmpty()
        out += if (text.isEmpty()) {
            "(OCR read no text from this frame.)\n"
        } else {
            "```\n$text\n```\n"
        }
        return out.toString()
    }
}
