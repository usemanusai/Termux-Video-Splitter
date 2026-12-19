package dev.usemanusai.videosplitter.figma

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class BackendProtocolTest {

    @Test
    fun `endpoints are joined forgivingly`() {
        assertEquals(
            "http://192.168.1.20:8765/analyze",
            BackendProtocol.endpoint("192.168.1.20:8765/", BackendProtocol.ANALYZE_PATH),
        )
        assertEquals(
            "http://localhost:8765/extract",
            BackendProtocol.endpoint("  http://localhost:8765  ", BackendProtocol.EXTRACT_PATH),
        )
    }

    @Test
    fun `analyze and extract bodies carry the fields the backend reads`() {
        val analyze = MiniJson.parse(BackendProtocol.analyzeRequest("https://vimeo.com/123")).asJsonMap()
        assertEquals("https://vimeo.com/123", analyze?.get("url").asJsonString())

        val extract = MiniJson.parse(
            BackendProtocol.extractRequest(
                jobId = "abc", mode = FrameMode.INTERVAL, intervalMs = 2_500,
                longEdgePx = 1080, maxFrames = 8,
            ),
        ).asJsonMap()
        requireNotNull(extract)
        assertEquals("abc", extract["job_id"].asJsonString())
        assertEquals("interval", extract["mode"].asJsonString())
        assertEquals(2.5, extract["interval_seconds"].asJsonDouble())
        assertEquals(1080, extract["quality_height"].asJsonInt())
        assertEquals(8, extract["max_frames"].asJsonInt())
    }

    @Test
    fun `an analyze reply is read from the shapes the backend may use`() {
        val body = """
            {"job_id": "j-42", "title": "Skale demo", "duration": 12.5,
             "width": 1920, "height": 1080,
             "qualities": [{"height": 1080}, {"height": 720}],
             "scene_times": [0, 3.2, 7.1],
             "suggestions": {"frames": 3, "quality": 1080}}
        """.trimIndent()
        val analysis = BackendProtocol.parseAnalysis(body)
        assertTrue(analysis.ok)
        assertEquals("j-42", analysis.jobId)
        assertEquals("Skale demo", analysis.title)
        assertEquals(12_500L, analysis.info.durationMs)
        assertEquals(1920, analysis.info.width)
        assertEquals(1080, analysis.info.height)
        assertEquals(listOf(1080, 720), analysis.qualities)
        assertEquals(listOf(0L, 3200L, 7100L), analysis.sceneTimesMs)
        assertEquals(3, analysis.suggestedFrames)
        assertEquals(1080, analysis.suggestedQualityHeight)
    }

    @Test
    fun `duration in milliseconds is preferred over seconds`() {
        val analysis = BackendProtocol.parseAnalysis("""{"job_id": "x", "duration_ms": 8000, "duration": 99}""")
        assertEquals(8_000L, analysis.info.durationMs)
    }

    @Test
    fun `a reply with an error is reported honestly`() {
        val analysis = BackendProtocol.parseAnalysis("""{"error": "login-gated video"}""")
        assertFalse(analysis.ok)
        assertEquals("login-gated video", analysis.error)
        assertNull(analysis.jobId)
    }

    @Test
    fun `a reply without a job id is an error, not an empty success`() {
        val analysis = BackendProtocol.parseAnalysis("""{"duration": 5}""")
        assertFalse(analysis.ok)
        assertTrue(analysis.error!!.contains("job_id"))
    }

    @Test
    fun `a non-json reply is an error`() {
        val analysis = BackendProtocol.parseAnalysis("<html>not found</html>")
        assertFalse(analysis.ok)
        assertTrue(analysis.error != null)
    }

    @Test
    fun `frame urls are collected in reply order and deduplicated`() {
        val body = """
            {"frames": [
              {"url": "http://localhost:8765/frames/a.jpg", "t": 0},
              "http://localhost:8765/frames/b.jpg",
              "http://localhost:8765/frames/a.jpg"
            ]}
        """.trimIndent()
        assertEquals(
            listOf("http://localhost:8765/frames/a.jpg", "http://localhost:8765/frames/b.jpg"),
            BackendProtocol.parseFrameUrls(body),
        )
    }

    @Test
    fun `a reply with no frames yields nothing`() {
        assertTrue(BackendProtocol.parseFrameUrls("""{"frames": []}""").isEmpty())
        assertTrue(BackendProtocol.parseFrameUrls("nope").isEmpty())
    }
}
