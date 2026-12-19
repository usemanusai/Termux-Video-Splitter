package dev.usemanusai.videosplitter.figma

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

class StripManifestTest {

    private val info = VideoInfo(durationMs = 8_000, width = 1920, height = 1080)

    private fun job(
        jobId: String = "20260101-120000-frames",
        fingerprint: String = StripManifest.fingerprintOfUrl("https://vimeo.com/123?utm_source=x"),
        page: String = "Inspiration",
    ) = StripJob(
        page = page,
        jobId = jobId,
        source = StripSource(StripSource.KIND_URL, "https://vimeo.com/123", fingerprint),
        info = info,
        settings = PlanSettings(mode = FrameMode.SCENE, maxFrames = 3),
        plan = FramePlan(listOf(0L, 4000L, 7900L), PlanSettings(mode = FrameMode.SCENE, maxFrames = 3)),
        layout = StripGeometry.layout(info, 1920, 3),
        generatedAtMs = 1_767_000_000_000,
        frames = listOf(
            StripFrame(1, 0, "frames/frame-0001.jpg"),
            StripFrame(2, 4000, "frames/frame-0002.jpg"),
            StripFrame(3, 7900, "frames/frame-0003.jpg"),
        ),
    )

    @Test
    fun `geometry follows the video's aspect ratio and the gap`() {
        val layout = StripGeometry.layout(info, 1920, frameCount = 3, gapPx = 24)
        assertEquals(1920, layout.frameWidthPx)
        assertEquals(1080, layout.frameHeightPx)
        assertEquals(1920 * 3 + 24 * 2, layout.stackWidthPx)
        assertEquals(1080, layout.stackHeightPx)
        assertTrue(kotlin.math.abs(layout.aspectRatio - 16.0 / 9.0) < 0.01)
    }

    @Test
    fun `geometry scales down to the requested long edge`() {
        val layout = StripGeometry.layout(VideoInfo(8_000, 3840, 2160), 1080, frameCount = 2)
        assertEquals(1080, layout.frameWidthPx)
        assertEquals(608, layout.frameHeightPx)
        assertEquals(1080 * 2 + 24, layout.stackWidthPx)
    }

    @Test
    fun `a portrait video keeps its portrait frames`() {
        val layout = StripGeometry.layout(VideoInfo(8_000, 1080, 1920), 960, frameCount = 1)
        assertEquals(540, layout.frameWidthPx)
        assertEquals(960, layout.frameHeightPx)
    }

    @Test
    fun `an empty strip has no width`() {
        assertEquals(0, StripGeometry.layout(info, 1920, 0).stackWidthPx)
    }

    @Test
    fun `url fingerprints ignore tracking params, fragments and letter case`() {
        val a = StripManifest.fingerprintOfUrl("https://Vimeo.com/123/?utm_source=news#t=1")
        val b = StripManifest.fingerprintOfUrl("https://vimeo.com/123")
        assertEquals(a, b)
        assertTrue(a.startsWith("url:https://vimeo.com/123"))
    }

    @Test
    fun `url fingerprints keep the parameter that identifies the video`() {
        val first = StripManifest.fingerprintOfUrl("https://www.youtube.com/watch?v=AAA&t=30")
        val second = StripManifest.fingerprintOfUrl("https://www.youtube.com/watch?v=BBB")
        assertTrue(first != second, "two different videos must not share a fingerprint")
        assertTrue(first.endsWith("?v=AAA"))
    }

    @Test
    fun `a schemeless link keeps the parameter that identifies the video`() {
        val first = StripManifest.fingerprintOfUrl("youtube.com/watch?v=AAA")
        val second = StripManifest.fingerprintOfUrl("youtube.com/watch?v=BBB")
        assertTrue(first != second, "schemeless videos must not share a fingerprint")
        assertEquals(StripManifest.fingerprintOfUrl("https://youtube.com/watch?v=AAA"), first)
    }

    @Test
    fun `url fingerprints keep a case-sensitive path`() {
        assertTrue(
            StripManifest.fingerprintOfUrl("https://vimeo.com/AbC") !=
                StripManifest.fingerprintOfUrl("https://vimeo.com/abc"),
        )
    }

    @Test
    fun `file fingerprints include name, size and duration`() {
        val fingerprint = StripManifest.fingerprintOfFile("Clip.MOV", 2048, 8_000)
        assertEquals("file:clip.mov:2048:8000", fingerprint)
    }

    @Test
    fun `the manifest round-trips through the reader`() {
        val text = StripManifest.json(job())
        val parsed = MiniJson.parse(text).asJsonMap()
        requireNotNull(parsed)
        assertEquals("20260101-120000-frames", parsed["jobId"].asJsonString())
        assertEquals("Inspiration", parsed["page"].asJsonString())
        val video = parsed["video"].asJsonMap()
        assertEquals(8_000L, video?.get("durationMs").asJsonLong())
        val strip = parsed["strip"].asJsonMap()
        assertEquals(5808, strip?.get("stackWidthPx").asJsonInt())
        assertEquals(3, parsed["frames"].asJsonList()?.size)
        assertEquals(info, StripManifest.videoInfo(text))
    }

    @Test
    fun `the markdown names the stack, the frames and the earlier exports`() {
        val text = StripManifest.markdown(job().copy(earlierExports = listOf("20251231-090000-frames")))
        assertTrue(text.contains("# Filmstrip — Inspiration"))
        assertTrue(text.contains("5808px wide"))
        assertTrue(text.contains("frames/frame-0002.jpg"))
        assertTrue(text.contains("20251231-090000-frames"))
    }

    @Test
    fun `earlier exports of the same video are found and others ignored`() {
        val first = StripManifest.json(job(jobId = "older-frames", page = "A"))
        val second = StripManifest.json(
            job(jobId = "other-video", fingerprint = StripManifest.fingerprintOfUrl("https://vimeo.com/999")),
        )
        val wanted = StripManifest.fingerprintOfUrl("https://vimeo.com/123")
        assertEquals(listOf("older-frames"), StripManifest.duplicates(listOf(first, second), wanted))
    }

    @Test
    fun `an unreadable manifest is skipped, not fatal`() {
        val wanted = StripManifest.fingerprintOfUrl("https://vimeo.com/123")
        assertTrue(StripManifest.duplicates(listOf("not json", "{}"), wanted).isEmpty())
        assertTrue(StripManifest.duplicates(emptyList(), wanted).isEmpty())
        assertTrue(StripManifest.duplicates(listOf(StripManifest.json(job())), "").isEmpty())
    }
}
