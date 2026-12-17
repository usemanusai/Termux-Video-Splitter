package dev.usemanusai.videosplitter.recon

/**
 * Extracts structured agent activity from the OCR text of a screenshot.
 * Everything here is mechanical and cites the frame it came from: a tool call
 * is a command line visible on the screen, a thinking span is a harness's
 * thinking indicator plus the text shown around it, a prompt is text the
 * harness marked as the user's input.
 */
object SignalExtractor {

    data class ToolCall(val tool: String, val command: String, val tMs: Long, val frameId: String)
    data class ThinkingSpan(val tMs: Long, val frameId: String, val indicator: String, val excerpt: String)
    data class UserPrompt(val tMs: Long, val frameId: String, val text: String)
    data class Signals(
        val toolCalls: List<ToolCall>,
        val thinking: List<ThinkingSpan>,
        val prompts: List<UserPrompt>,
    )

    /**
     * Command-leading patterns. A tool call is claimed only when the line
     * looks like an invocation: a shell prompt before it, or the line starts
     * with a known executable name.
     */
    private val commandPrefix = Regex(
        """^\s*(?:[$>#]\s+|PS\s+\S+>\s*|\w+@\S+[:~][^\s]*\$\s+)?(""" +
            listOf(
                "git", "gh", "rg", "grep", "find", "ls", "cat", "sed", "awk", "head", "tail",
                "cd", "mkdir", "rm", "cp", "mv", "chmod", "chown", "tar", "zip", "unzip",
                "curl", "wget", "ssh", "scp", "rsync",
                "python3?", "pip3?", "pytest", "uv", "poetry",
                "node", "npm", "npx", "pnpm", "yarn", "bun", "deno", "tsc", "eslint", "prettier",
                "cargo", "rustc", "go", "javac?", "gradle", "./gradlew", "mvn",
                "docker", "kubectl", "helm", "terraform",
                "make", "cmake", "gcc", "g\\+\\+", "clang",
                "ffmpeg", "ffprobe", "sqlite3", "psql", "mysql", "redis-cli",
                "echo", "export", "source", "sudo", "which", "env",
            ).joinToString("|") +
            """)\b(.*)$""",
        RegexOption.IGNORE_CASE,
    )

    /** Tools that are invoked as harness tools rather than shell commands. */
    private val harnessTool: List<Pair<Regex, String>> = listOf(
        Pair(Regex("(?i)\\b(web[_ ]?search|searched the web|searching the web)\\b"), "web_search"),
        Pair(Regex("(?i)\\b(web[_ ]?fetch|fetching (?:the )?(?:page|url))\\b"), "web_fetch"),
        Pair(Regex("(?i)\\b(read|reading) (?:the )?file\\b"), "read_file"),
        Pair(Regex("(?i)\\b(edited?|editing|applied? (?:an? )?(?:edit|diff|patch))\\b"), "edit_file"),
        Pair(Regex("(?i)\\b(wrote?|writing|created?) (?:the )?file\\b"), "write_file"),
        Pair(Regex("(?i)\\b(ran?|running|executed?|executing) (?:the )?(?:command|tests?|build)\\b"), "run_command"),
        Pair(Regex("(?i)\\b(list|listing) (?:the )?(?:files|directory)\\b"), "list_files"),
        Pair(Regex("(?i)\\b(browser|browsing|opened? (?:the )?browser)\\b"), "browser"),
    )

    private val thinkingIndicator = listOf(
        Regex("(?i)^\\s*thinking[\\s.()?!…]*$"),
        Regex("(?i)^\\s*thought for \\d+(?:\\.\\d+)?\\s*(?:s|sec|seconds)\\s*$"),
        Regex("(?i)^\\s*reasoning\\b.*$"),
        Regex("(?i)^\\s*analyz(?:ing|e)\\b.*$"),
        Regex("(?i)^\\s*planning\\b.*$"),
        Regex("(?i)^\\s*checking\\b.*$"),
        Regex("(?i)^\\s*investigat(?:ing|e)\\b.*$"),
    )

    private val promptMarker = listOf(
        Regex("(?i)^\\s*(?:you|user|prompt|request|task)\\s*[:>]\\s*(.+)$"),
        Regex("(?i)^\\s*(?:asked|requested)\\s*[:>]\\s*(.+)$"),
    )

    fun extract(frames: List<FrameRecord>): Signals {
        val toolCalls = mutableListOf<ToolCall>()
        val thinking = mutableListOf<ThinkingSpan>()
        val prompts = mutableListOf<UserPrompt>()
        // OCR, layout-aware OCR and vision transcribe the same pixels, so the
        // same visible line can surface from more than one source; keep the
        // first sighting of each distinct signal per frame.
        val seenTools = HashSet<Triple<String, String, String>>()
        val seenThinking = HashSet<Pair<String, String>>()
        val seenPrompts = HashSet<Pair<String, String>>()
        for (frame in frames) {
            // Mine the layout-aware body text when the pixel boxes are known
            // (it keeps status-bar noise out), else the raw OCR text, and
            // always the vision transcription: whichever read the pixels
            // best wins.
            val layoutText = frame.ocrLayout?.takeIf { it.lines.isNotEmpty() }?.bodyText()
            val sources = buildList {
                if (layoutText != null) add(layoutText) else frame.ocrText?.let(::add)
                frame.vision?.visibleText?.takeIf { it.isNotBlank() }?.let(::add)
            }
            for (text in sources) {
            for (rawLine in text.lines()) {
                val line = rawLine.trim()
                if (line.isEmpty()) continue
                commandPrefix.find(line)?.let { match ->
                    val tool = match.groupValues[1].lowercase()
                        .replace("./gradlew", "gradle").removePrefix("./")
                        .let { if (it == "python" || it == "python3") "python" else it }
                        .let { if (it == "pip" || it == "pip3") "pip" else it }
                    val command = line.trimStart('[', '$', '>', ' ', '\t')
                    if (seenTools.add(Triple(tool, command, frame.id))) {
                        toolCalls += ToolCall(tool, command, frame.tMs, frame.id)
                    }
                }
                for ((regex, name) in harnessTool) {
                    if (regex.containsMatchIn(line)) {
                        if (seenTools.add(Triple(name, line, frame.id))) {
                            toolCalls += ToolCall(name, line, frame.tMs, frame.id)
                        }
                        break
                    }
                }
                for (regex in thinkingIndicator) {
                    if (regex.containsMatchIn(line)) {
                        if (seenThinking.add(line to frame.id)) {
                            thinking += ThinkingSpan(frame.tMs, frame.id, line, excerpt(frame, line))
                        }
                        break
                    }
                }
                for (regex in promptMarker) {
                    val match = regex.find(line)
                    if (match != null) {
                        val value = match.groupValues[1].trim()
                        if (value.length >= 8 && seenPrompts.add(value to frame.id)) {
                            prompts += UserPrompt(frame.tMs, frame.id, value)
                        }
                        break
                    }
                }
            }
            }
        }
        return Signals(toolCalls, thinking, prompts)
    }

    /** A short excerpt of the text around a thinking indicator on the same frame. */
    private fun excerpt(frame: FrameRecord, indicator: String): String {
        val lines = (frame.ocrText ?: "").lines().map { it.trim() }.filter { it.isNotEmpty() }
        val index = lines.indexOfFirst { it == indicator.trim() }
        if (index < 0) return ""
        val around = lines.drop(index + 1).take(3).joinToString(" ")
        return around.take(240)
    }
}
