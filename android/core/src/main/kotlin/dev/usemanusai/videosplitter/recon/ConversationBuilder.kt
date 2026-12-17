package dev.usemanusai.videosplitter.recon

/**
 * Pairs the user prompts the reconstruction found with everything that
 * followed each one: the frames shown, the tool calls made, the thinking
 * spans, until the next prompt or the end of the session. This is the
 * conversation timeline of the agent session, as far as it was visible.
 */
object ConversationBuilder {

    data class Turn(
        val index: Int,
        val startMs: Long,
        val prompt: String,
        val promptFrameId: String,
        val endMs: Long,
        val frameIds: List<String>,
        val toolCalls: List<SignalExtractor.ToolCall>,
        val thinkingCount: Int,
    )

    fun build(session: SessionInput, signals: SignalExtractor.Signals): List<Turn> {
        // The same prompt can be sighted more than once: by several readers
        // on one frame, or across consecutive frames while the screen never
        // settled to anything new. Collapse those. A repeat that comes after
        // the screen settled to a new state is a genuine new turn and stays.
        val perFrame = LinkedHashMap<String, SignalExtractor.UserPrompt>()
        for (prompt in signals.prompts.sortedBy { it.tMs }) {
            val existing = perFrame[prompt.frameId]
            if (existing == null || prompt.text.length > existing.text.length) {
                perFrame[prompt.frameId] = prompt
            }
        }
        val promptFrameIds = perFrame.keys.toSet()
        val states = session.frames.filter { it.frameClass == "state" }
        val kept = mutableListOf<SignalExtractor.UserPrompt>()
        for (prompt in perFrame.values.sortedBy { it.tMs }) {
            val previous = kept.lastOrNull()
            val sameText = previous != null &&
                previous.text.trim().equals(prompt.text.trim(), ignoreCase = true)
            // "The screen never settled to anything new" ignores the prompt
            // frames themselves: they are the same prompt being sighted again.
            val screenUnchanged = previous != null &&
                states.none {
                    it.tMs > previous.tMs && it.tMs < prompt.tMs && it.id !in promptFrameIds
                }
            if (sameText && screenUnchanged) continue
            kept += prompt
        }
        val prompts = kept
        if (prompts.isEmpty()) return emptyList()
        val turns = mutableListOf<Turn>()
        for ((index, prompt) in prompts.withIndex()) {
            val endMs = prompts.getOrNull(index + 1)?.tMs ?: session.endedMs
            val frames = session.frames.filter { it.tMs in prompt.tMs until endMs }.map { it.id }
            val calls = signals.toolCalls.filter { it.tMs in prompt.tMs until endMs }
            val thinking = signals.thinking.count { it.tMs in prompt.tMs until endMs }
            turns += Turn(
                index = index + 1,
                startMs = prompt.tMs,
                prompt = prompt.text,
                promptFrameId = prompt.frameId,
                endMs = endMs,
                frameIds = frames,
                toolCalls = calls,
                thinkingCount = thinking,
            )
        }
        return turns
    }

    fun toJsonl(turns: List<Turn>): String {
        if (turns.isEmpty()) return ""
        return turns.joinToString("") { turn ->
            Json.encode(
                linkedMapOf(
                    "type" to "conversation_turn",
                    "turn" to turn.index,
                    "t_ms" to turn.startMs,
                    "end_ms" to turn.endMs,
                    "prompt" to turn.prompt,
                    "prompt_frame" to turn.promptFrameId,
                    "frames" to turn.frameIds,
                    "tool_calls" to turn.toolCalls.map { call ->
                        linkedMapOf("tool" to call.tool, "command" to call.command, "frame" to call.frameId)
                    },
                    "thinking_spans" to turn.thinkingCount,
                ),
            ) + "\n"
        }
    }
}
