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
        // The same prompt can be sighted on several consecutive frames (and
        // by more than one reader), which would split one conversation turn
        // into many; keep the first sighting of each distinct prompt text.
        val seen = HashSet<String>()
        val prompts = signals.prompts
            .sortedBy { it.tMs }
            .filter { seen.add(it.text.trim().lowercase()) }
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
