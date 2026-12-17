package dev.usemanusai.videosplitter.recon

/**
 * Renders the session's workflow as a mermaid flowchart: states as nodes,
 * the screen's own progression as solid edges, returns to earlier screens as
 * dashed edges. Node labels carry the frame id and the first readable words
 * on that screen, so the graph stays grounded in the bundle.
 */
object WorkflowGraph {

    private const val MAX_NODES = 24
    private const val MAX_LABEL = 40

    fun mermaid(session: SessionInput): String? {
        val states = session.frames.filter { it.frameClass == "state" }
        if (states.size < 2) return null
        val kept = if (states.size > MAX_NODES) {
            // Thin uniformly so the graph stays readable; every thinned state
            // is still in the timeline and the translation files.
            val step = states.size.toDouble() / MAX_NODES
            (0 until MAX_NODES).map { states[(it * step).toInt()] }
        } else {
            states
        }
        val byId = kept.associateBy { it.id }
        val out = StringBuilder()
        out.append("flowchart TD\n")
        for (state in kept) {
            val text = state.ocrText?.lines()?.firstOrNull { it.isNotBlank() }?.trim()
                ?: state.vision?.summary?.take(MAX_LABEL)
                ?: "(no text read)"
            out.append("    ${state.id}[\"${state.id} — ${text.take(MAX_LABEL).replace("\"", "'")}\"]\n")
        }
        // Sequential progression between kept states.
        val forward = LinkedHashMap<Pair<String, String>, Int>()
        for (i in 0 until kept.size - 1) {
            val key = kept[i].id to kept[i + 1].id
            forward[key] = (forward[key] ?: 0) + 1
        }
        for ((key, count) in forward) {
            val label = if (count > 1) "|\"×$count\"|" else ""
            out.append("    ${key.first} -->$label ${key.second}\n")
        }
        // Returns: dashed edges from the state showing just before the return
        // back to the screen the session returned to.
        for (returnRecord in session.returns) {
            if (!byId.containsKey(returnRecord.sameAsFrameId)) continue
            val before = kept.lastOrNull { it.tMs < returnRecord.tMs && it.id != returnRecord.sameAsFrameId }
            if (before != null) {
                out.append(
                    "    ${before.id} -. \"return +${returnRecord.awayMs / 1000.0}s\" .-> ${returnRecord.sameAsFrameId}\n",
                )
            }
        }
        return out.toString()
    }
}
