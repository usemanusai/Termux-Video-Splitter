package dev.usemanusai.videosplitter.recon

/**
 * Signatures of the agentic AI harnesses this pipeline knows how to recognise
 * on screen. Every signature is matched case-insensitively against OCR text.
 * A harness is only ever claimed with its evidence: the frame ids whose text
 * matched.
 */
data class HarnessSignature(
    val id: String,
    val name: String,
    /** Strong markers: one match is nearly conclusive. */
    val strong: List<Regex> = emptyList(),
    /** Weak markers: several are needed for a confident verdict. */
    val weak: List<Regex> = emptyList(),
    /** Marker regexes that identify the harness's thinking/thought display. */
    val thinking: List<Regex> = listOf(
        Regex("(?i)\\bthinking\\b"),
        Regex("(?i)thought for \\d+"),
        Regex("(?i)\\breasoning\\b"),
    ),
)

object HarnessRegistry {

    val all: List<HarnessSignature> = listOf(
        HarnessSignature(
            id = "capy",
            name = "Capy",
            strong = listOf(Regex("(?i)\\bcapy\\b"), Regex("(?i)capy\\.ai")),
        ),
        HarnessSignature(
            id = "claude-code",
            name = "Claude Code (CLI)",
            strong = listOf(
                Regex("(?i)claude code"),
                Regex("(?i)\\bclaude\\b.*(?i)\\b(coding|terminal|cli)\\b"),
                Regex("(?i)anthropic"),
            ),
        ),
        HarnessSignature(
            id = "claude-web",
            name = "Claude (web)",
            weak = listOf(Regex("(?i)\\bclaude\\b"), Regex("(?i)sonnet|opus|haiku")),
        ),
        HarnessSignature(
            id = "cursor",
            name = "Cursor",
            strong = listOf(Regex("(?i)\\bcursor\\b")),
        ),
        HarnessSignature(
            id = "copilot",
            name = "GitHub Copilot",
            strong = listOf(Regex("(?i)copilot")),
        ),
        HarnessSignature(
            id = "chatgpt",
            name = "ChatGPT",
            strong = listOf(Regex("(?i)chatgpt"), Regex("(?i)openai")),
            weak = listOf(Regex("(?i)\\bgpt-[345o]"),
                Regex("(?i)\\bo1\\b|\\bo3\\b|\\bo4\\b")),
        ),
        HarnessSignature(
            id = "gemini",
            name = "Gemini",
            strong = listOf(Regex("(?i)\\bgemini\\b")),
            weak = listOf(Regex("(?i)google ai|aistudio|ai studio")),
        ),
        HarnessSignature(
            id = "manus",
            name = "Manus",
            strong = listOf(Regex("(?i)\\bmanus\\b")),
        ),
        HarnessSignature(
            id = "devin",
            name = "Devin",
            strong = listOf(Regex("(?i)\\bdevin\\b")),
        ),
        HarnessSignature(
            id = "windsurf",
            name = "Windsurf",
            strong = listOf(Regex("(?i)windsurf")),
            weak = listOf(Regex("(?i)codeium")),
        ),
        HarnessSignature(
            id = "aider",
            name = "Aider",
            strong = listOf(Regex("(?i)\\baider\\b")),
        ),
        HarnessSignature(
            id = "codex",
            name = "Codex CLI",
            strong = listOf(Regex("(?i)codex")),
        ),
        HarnessSignature(
            id = "zed",
            name = "Zed",
            strong = listOf(Regex("(?i)\\bzed\\b")),
        ),
        HarnessSignature(
            id = "jetbrains",
            name = "JetBrains IDE (Junie/AI assistant)",
            strong = listOf(
                Regex("(?i)intellij|pycharm|webstorm|goland|android studio|jetbrains"),
            ),
            weak = listOf(Regex("(?i)junie|assistant")),
        ),
        HarnessSignature(
            id = "vscode",
            name = "VS Code",
            strong = listOf(Regex("(?i)visual studio code|\\bvscode\\b")),
        ),
        HarnessSignature(
            id = "termux",
            name = "Termux / shell session",
            strong = listOf(Regex("(?i)termux")),
            weak = listOf(
                Regex("(?i)\\$\\s*$|\\$\\s"),
                Regex("(?i)pkg install|apt install"),
            ),
        ),
    )

    /** Score every harness against one frame's OCR text. */
    fun score(text: String?): Pair<HarnessSignature, Int>? {
        if (text.isNullOrBlank()) return null
        var best: Pair<HarnessSignature, Int>? = null
        for (harness in all) {
            var score = 0
            for (regex in harness.strong) {
                val hits = regex.findAll(text).count()
                if (hits > 0) score += 4 * hits
            }
            for (regex in harness.weak) {
                val hits = regex.findAll(text).count()
                if (hits > 0) score += hits
            }
            if (score > 0 && (best == null || score > best.second)) {
                best = harness to score
            }
        }
        return best
    }

    /**
     * Score harnesses against a vision model's attribution of the frame. A
     * harness id or name reported by the model counts as strong evidence,
     * because the model reads layout and logos, not just text lines.
     */
    fun scoreVision(vision: VisionAnalysis?): Pair<HarnessSignature, Int>? {
        vision ?: return null
        val id = vision.harness?.trim()?.lowercase()
        val name = vision.harnessName?.trim()?.lowercase()
        if (id.isNullOrBlank() && name.isNullOrBlank()) return null
        for (harness in all) {
            if (!id.isNullOrBlank() && (harness.id == id || harness.name.lowercase() == id)) {
                return harness to 8
            }
        }
        for (harness in all) {
            if (!name.isNullOrBlank() && harness.name.lowercase().contains(name)) {
                return harness to 6
            }
        }
        return null
    }
}
