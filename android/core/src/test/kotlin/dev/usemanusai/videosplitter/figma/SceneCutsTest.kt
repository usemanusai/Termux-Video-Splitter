package dev.usemanusai.videosplitter.figma

import kotlin.math.abs
import kotlin.random.Random
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull
import kotlin.test.assertTrue

class SceneCutsTest {

    private fun frame(seed: Int, width: Int = 16, height: Int = 9): FrameSignature {
        val rng = Random(seed)
        return FrameSignature(width, height, IntArray(width * height) { rng.nextInt(256) })
    }

    /** The same picture with a little sensor-style noise in it: motion, not a cut. */
    private fun jittered(source: FrameSignature, amount: Int = 12): FrameSignature {
        val rng = Random(source.pixels.size)
        val pixels = source.pixels.map { (it + rng.nextInt(amount + 1) - amount / 2).coerceIn(0, 255) }.toIntArray()
        return FrameSignature(source.width, source.height, pixels)
    }

    @Test
    fun `mean absolute difference is normalised and handled across sizes`() {
        assertEquals(0.0, frame(1).meanAbsDiff(frame(1)), 1e-9)
        assertTrue(frame(1).meanAbsDiff(frame(2)) > 0.2)
        assertEquals(1.0, frame(1).meanAbsDiff(FrameSignature(4, 4, IntArray(16))), 1e-9)
    }

    @Test
    fun `the opening frame counts as the first cut`() {
        val detector = SceneCutDetector()
        assertEquals(0L, detector.onSample(0, frame(1)))
        assertEquals(listOf(0L), detector.cuts)
    }

    @Test
    fun `motion and noise do not register cuts`() {
        val detector = SceneCutDetector()
        detector.onSample(0, frame(7))
        for (t in 500L..5000L step 500L) {
            assertNull(detector.onSample(t, jittered(frame(7))), "unexpected cut at $t")
        }
        assertEquals(1, detector.cuts.size)
    }

    @Test
    fun `a new scene registers a cut`() {
        val detector = SceneCutDetector()
        detector.onSample(0, frame(1))
        assertNull(detector.onSample(500, frame(1)))
        assertEquals(1000L, detector.onSample(1000, frame(9)))
        assertEquals(listOf(0L, 1000L), detector.cuts)
    }

    @Test
    fun `cuts closer together than the minimum gap collapse into one`() {
        val detector = SceneCutDetector(CutConfig(minGapMs = 1000))
        detector.onSample(0, frame(1))
        assertEquals(1200L, detector.onSample(1200, frame(5)))
        assertNull(detector.onSample(1500, frame(11)))
        assertEquals(listOf(0L, 1200L), detector.cuts)
    }

    @Test
    fun `the first frame can be excluded`() {
        val detector = SceneCutDetector(CutConfig(keepFirstFrame = false))
        assertNull(detector.onSample(0, frame(1)))
        assertEquals(800L, detector.onSample(800, frame(4)))
        assertEquals(listOf(800L), detector.cuts)
    }

    @Test
    fun `a caller supplied score is used instead of comparing pixels`() {
        val detector = SceneCutDetector()
        detector.onSample(0, frame(1))
        assertNull(detector.onSample(250, frame(1), score = abs(0.01)))
        assertEquals(500L, detector.onSample(500, frame(1), score = 0.9))
    }
}
