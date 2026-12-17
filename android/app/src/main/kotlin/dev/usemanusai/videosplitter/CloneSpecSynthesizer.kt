package dev.usemanusai.videosplitter

/**
 * Turns the finished mechanical reconstruction into a clone spec with one
 * LLM call over the configured endpoint: the reconstructed system prompt,
 * the tool inventory with schemas, and the agent loop as pseudocode. Every
 * section the model cannot ground in the trace must be labeled as inference
 * by the prompt; the mechanical evidence files ship alongside it either way.
 */
object CloneSpecSynthesizer {
    fun synthesize(client: OpenAiVisionClient, reconstruction: String, trace: String): String {
        val prompt = """You are given a mechanical, evidence-cited reconstruction of an agentic AI coding session, reconstructed frame by frame from screen recordings. Produce a CLONE SPEC: everything a developer needs to rebuild a harness that reproduces the observed behavior.

Rules:
- Ground every claim in the supplied reconstruction or trace and cite frame ids where they exist.
- Anything not directly evidenced must be clearly labeled `INFERENCE:` on its own line.
- Do not invent tool outputs, file contents, or conversations that were never visible.

Output markdown with exactly these sections:
# Clone spec
## Reconstructed system prompt
## Tool inventory and schemas
## Agent loop (pseudocode)
## Workflow reproduction steps
## Confidence and open questions

--- RECONSTRUCTION.md ---
$reconstruction

--- agent_trace.jsonl ---
$trace"""

        val body = client.complete(prompt).trim()
        return if (body.startsWith("# ")) body else "# Clone spec\n\n$body\n"
    }
}
