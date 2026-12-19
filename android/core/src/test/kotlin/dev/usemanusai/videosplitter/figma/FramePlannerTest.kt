package dev.usemanusai.videosplitter.figma

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

class FramePlannerTest {

    private val hd = VideoInfo(durationMs = 10_000, width = 1920, height = 1080)

    @Test
    fun `scene plan keeps every cut when it fits the budget`() {
        val times = FramePlanner.sceneTimes(listOf(0, 2000, 5000, 9000), 10_000, maxFrames = 12)
        assertEquals(listOf(0L, 2000L, 5000L, 9000L), times)
    }

    @Test
    fun `scene plan thins evenly and keeps both ends`() {
        val cuts = (0..99).map { it * 100L }
        val times = FramePlanner.sceneTimes(cuts, 10_000, maxFrames = 5)
        assertEquals(5, times.size)
        assertEquals(0L, times.first())
        assertEquals(9900L, times.last())
        assertTrue(times.zipWithNext().all { (a, b) -> a < b })
    }

    @Test
    fun `scene plan ignores cuts outside the video and duplicates`() {
        val times = FramePlanner.sceneTimes(listOf(-5, 0, 0, 1000, 20_000), 5000, maxFrames = 8)
        assertEquals(listOf(0L, 1000L), times)
    }

    @Test
    fun `a single frame budget survives and keeps one cut`() {
        assertEquals(listOf(0L), FramePlanner.sceneTimes(listOf(0, 1000, 2000), 5000, maxFrames = 1))
    }

    @Test
    fun `interval plan centres frames inside their slot`() {
        val times = FramePlanner.intervalTimes(5_000, 1_000, maxFrames = 20)
        assertEquals(listOf(500L, 1500L, 2500L, 3500L, 4500L), times)
    }

    @Test
    fun `interval plan widens spacing to honour the frame budget`() {
        val times = FramePlanner.intervalTimes(60_000, 500, maxFrames = 6)
        assertEquals(6, times.size)
        assertEquals(5_000L, times[0])
        assertEquals(55_000L, times.last())
        assertTrue(times.all { it in 0 until 60_000 })
    }

    @Test
    fun `an empty or zero duration yields no frames`() {
        assertTrue(FramePlanner.intervalTimes(0, 1_000, 12).isEmpty())
        assertTrue(FramePlanner.plan(VideoInfo(0, 1920, 1080), emptyList(), PlanSettings()).timestampsMs.isEmpty())
    }

    @Test
    fun `export never upscales past the video's own resolution`() {
        assertEquals(1280, FramePlanner.exportLongEdge(VideoInfo(10_000, 1280, 720), 1920))
        assertEquals(1920, FramePlanner.exportLongEdge(hd, 1920))
        assertEquals(1280, FramePlanner.exportLongEdge(VideoInfo(10_000, 3840, 1280), 1280))
        assertEquals(1920, FramePlanner.exportLongEdge(hd, 0))
    }

    @Test
    fun `quality step reports the nearest offered height`() {
        assertEquals(1080, FramePlanner.qualityStep(PlanSettings(longEdgePx = 1000), VideoInfo(10_000, 4000, 1000)))
    }

    @Test
    fun `suggestion prefers scene cuts when a video has a workable number`() {
        val scene = FramePlanner.suggestion(hd, cutCount = 9)
        assertEquals(FrameMode.SCENE, scene.mode)
        assertEquals(9, scene.maxFrames)
        assertEquals(1920, scene.longEdgePx)
    }

    @Test
    fun `suggestion falls back to an interval for a video with no cuts`() {
        val interval = FramePlanner.suggestion(VideoInfo(120_000, 1280, 720), cutCount = 1)
        assertEquals(FrameMode.INTERVAL, interval.mode)
        assertEquals(12, interval.maxFrames)
        assertTrue(interval.intervalMs > 0)
        assertEquals(1280, interval.longEdgePx)
    }

    @Test
    fun `suggested interval never collapses below half a second`() {
        val suggestion = FramePlanner.suggestion(VideoInfo(3_000, 1280, 720), cutCount = 0)
        assertTrue(suggestion.intervalMs >= 500)
    }

    @Test
    fun `durations read the way the panel labels them`() {
        assertEquals("12.4s", formatSeconds(12_400))
        assertEquals("12s", formatSeconds(12_000))
        assertEquals("0.5s", formatSeconds(500))
    }
}
