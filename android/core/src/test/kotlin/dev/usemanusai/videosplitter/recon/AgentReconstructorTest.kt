package dev.usemanusai.videosplitter.recon

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

class AgentReconstructorTest {

    private fun frame(id: String, tMs: Long, text: String?, frameClass: String = "state") =
        FrameRecord(id = id, tMs = tMs, frameClass = frameClass, file = "frames/$id.jpg", ocrText = text)

    private val session = SessionInput(
        sessionId = "20261217-140000",
        startedMs = 0,
        endedMs = 300_000,
        endReason = "stopped",
        frames = listOf(
            frame("f000001", 0, "Termux\n$ git status\n$ rg 'def main' src"),
            frame("f000002", 20_000, "Claude Code\nThinking...\nI will run the tests now\n$ pytest -q"),
            frame("f000003", 40_000, "Claude Code\nThought for 4s\nedited src/auth.py\n$ git commit -m fix"),
            frame("f000004", 200_000, "ChatGPT\nYou: summarize the diff please"),
            frame("f000005", 250_000, null, frameClass = "sample"),
        ),
        touches = listOf(TouchRecord(19_000, "tap", 0.5f, 0.5f, "screen_changed")),
    )

    @Test
    fun `identifies the primary harness with evidence`() {
        val result = AgentReconstructor().reconstruct(session)
        assertEquals("claude-code", result.primary?.harness?.id)
        assertTrue(result.primary!!.evidenceFrameIds.contains("f000002"))
        // The Termux shell and ChatGPT were also honestly visible on screen.
        assertEquals(
            listOf("termux", "chatgpt"),
            result.harnesses.filter { it !== result.primary }.map { it.harness.id },
        )
    }

    @Test
    fun `extracts tool calls with their frames`() {
        val result = AgentReconstructor().reconstruct(session)
        val tools = result.signals.toolCalls.map { it.tool }
        assertTrue("git" in tools)
        assertTrue("rg" in tools)
        assertTrue("pytest" in tools)
        val commit = result.signals.toolCalls.first { it.tool == "git" && it.command.contains("commit") }
        assertEquals("f000003", commit.frameId)
    }

    @Test
    fun `detects thinking spans`() {
        val result = AgentReconstructor().reconstruct(session)
        val indicators = result.signals.thinking.map { it.indicator }
        assertTrue(indicators.any { it.startsWith("Thinking") }, "indicators: $indicators")
        assertTrue(indicators.any { it.startsWith("Thought for") }, "indicators: $indicators")
    }

    @Test
    fun `splits workflow steps on harness change and gaps`() {
        val result = AgentReconstructor().reconstruct(session)
        assertTrue(result.steps.size >= 2, "steps: ${result.steps.map { it.harnessId }}")
        assertEquals("termux", result.steps.first().harnessId)
        assertTrue(result.steps.any { it.harnessId == "claude-code" })
    }

    @Test
    fun `counts untranslated frames and reports them as unknowns`() {
        val withGap = session.copy(
            frames = session.frames.map {
                if (it.id == "f000003") it.copy(ocrText = null) else it
            },
        )
        val result = AgentReconstructor().reconstruct(withGap)
        assertEquals(1, result.untranslatedFrames)
        assertTrue(result.unknowns.any { it.contains("1 of 4 state frames have neither OCR text nor a vision translation") })
    }

    @Test
    fun `vision analysis carries attribution when OCR reads nothing`() {
        val visionOnly = session.copy(
            frames = session.frames.map {
                if (it.id == "f000005") {
                    it.copy(
                        frameClass = "state",
                        vision = VisionAnalysis(
                            harness = "capy",
                            harnessName = "Capy",
                            summary = "Capy thread showing edits to a detector file.",
                            visibleText = "Edited FrameChangeDetector +47 -43\nThought for 16s",
                            elements = listOf("Thought for 16s", "Edited card"),
                            actions = listOf("file edited"),
                            model = "gpt-4o-mini",
                        ),
                    )
                } else {
                    it
                }
            },
        )
        val result = AgentReconstructor().reconstruct(visionOnly)
        assertTrue(result.harnesses.any { it.harness.id == "capy" }, "harnesses: ${result.harnesses.map { it.harness.id }}")
        val frame = visionOnly.frames.last()
        val perFrame = ReconstructionWriter.frameTranslation(visionOnly, frame, result)
        assertTrue(perFrame.contains("Vision translation"))
        assertTrue(perFrame.contains("gpt-4o-mini"))
        assertTrue(perFrame.contains("Thought for 16s"))
        // Vision text is mined for signals like OCR text is.
        assertTrue(result.signals.thinking.any { it.frameId == "f000005" })
    }

    @Test
    fun `a failed vision analysis is reported as an unknown`() {
        val failed = session.copy(
            frames = session.frames.map {
                if (it.id == "f000003") it.copy(ocrText = null, vision = VisionAnalysis(error = "HTTP 401")) else it
            },
        )
        val result = AgentReconstructor().reconstruct(failed)
        assertEquals(1, result.untranslatedFrames)
        assertTrue(result.unknowns.any { it.contains("failed their vision analysis") })
        assertTrue(result.unknowns.any { it.contains("neither OCR text nor a vision translation") })
    }

    @Test
    fun `conversation turns pair prompts with what followed`() {
        val result = AgentReconstructor().reconstruct(session)
        val turns = ConversationBuilder.build(session, result.signals)
        assertEquals(1, turns.size)
        val turn = turns.first()
        assertEquals("summarize the diff please", turn.prompt.takeLast(25))
        assertEquals("f000004", turn.promptFrameId)
        assertTrue(turn.frameIds.contains("f000004"))
        assertTrue(turn.endMs >= turn.startMs)
        val jsonl = ConversationBuilder.toJsonl(turns)
        assertTrue(jsonl.contains("\"conversation_turn\""))
        assertTrue(jsonl.contains("\"prompt\""))
    }

    @Test
    fun `repeated sightings of one prompt produce a single turn`() {
        val repeated = session.copy(
            frames = session.frames + listOf(
                frame("f000006", 210_000, "ChatGPT\nYou: summarize the diff please"),
                frame("f000007", 220_000, "ChatGPT\nYou: summarize the diff please"),
            ),
        )
        val result = AgentReconstructor().reconstruct(repeated)
        val turns = ConversationBuilder.build(repeated, result.signals)
        assertEquals(1, turns.size, "turns: ${turns.map { it.prompt }}")
        assertEquals("f000004", turns.first().promptFrameId)
    }

    @Test
    fun `a genuine re-send after the screen changed is its own turn`() {
        val resent = session.copy(
            frames = session.frames + listOf(
                frame("f000006", 210_000, "ChatGPT\nThinking...\ncomparing the diffs now"),
                frame("f000007", 220_000, "ChatGPT\nYou: summarize the diff please"),
            ),
        )
        val result = AgentReconstructor().reconstruct(resent)
        val turns = ConversationBuilder.build(resent, result.signals)
        assertEquals(2, turns.size, "turns: ${turns.map { it.promptFrameId }}")
        assertEquals("f000004", turns[0].promptFrameId)
        assertEquals("f000007", turns[1].promptFrameId)
    }

    @Test
    fun `two prompt readings on one frame collapse into one turn`() {
        val doubled = session.copy(
            frames = session.frames.map {
                if (it.id == "f000004") {
                    it.copy(
                        ocrText = "ChatGPT\nYou: summarize the diff please",
                        vision = VisionAnalysis(
                            harness = "chatgpt",
                            visibleText = "You: summarize the diff, including the test output",
                        ),
                    )
                } else {
                    it
                }
            },
        )
        val result = AgentReconstructor().reconstruct(doubled)
        val turns = ConversationBuilder.build(doubled, result.signals)
        assertEquals(1, turns.size, "turns: ${turns.map { it.prompt }}")
        assertEquals("summarize the diff, including the test output", turns.first().prompt.takeLast(45))
    }

    @Test
    fun `the workflow graph renders states and edges as mermaid`() {
        val graph = WorkflowGraph.mermaid(session)
        assertNotNull(graph)
        graph!!
        assertTrue(graph.startsWith("flowchart TD"))
        assertTrue(graph.contains("f000001["))
        assertTrue(graph.contains("-->"))
        // Single-state sessions render no graph at all.
        assertEquals(null, WorkflowGraph.mermaid(session.copy(frames = session.frames.take(1))))
    }

    @Test
    fun `writers emit parseable trace lines and markdown`() {
        val result = AgentReconstructor().reconstruct(session)
        val jsonl = ReconstructionWriter.agentTraceJsonl(session, result)
        val events = jsonl.trim().lines().map { Json.encode(mapOf("k" to it)) }
        assertTrue(events.isNotEmpty())
        assertTrue(jsonl.contains("\"harness\""))
        assertTrue(jsonl.contains("\"tool_call\""))
        val md = ReconstructionWriter.reconstructionMarkdown(session, result)
        assertTrue(md.contains("## Harness"))
        assertTrue(md.contains("Claude Code"))
        assertTrue(md.contains("## Tools used"))
        val translation = ReconstructionWriter.translationMarkdown(session, result)
        assertTrue(translation.contains("f000001"))
        val perFrame = ReconstructionWriter.frameTranslation(session, session.frames[1], result)
        assertTrue(perFrame.contains("pytest"))
    }
}
