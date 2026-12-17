package dev.usemanusai.videosplitter.timeline

import kotlin.math.abs
import kotlin.random.Random
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

class FrameChangeDetectorTest {

    private fun signature(seed: Int, width: Int = 32, height: Int = 32): FrameChangeDetector.Signature {
        val rng = Random(seed)
        return FrameChangeDetector.Signature(width, height, IntArray(width * height) { rng.nextInt(256) })
    }

    private fun shifted(signature: FrameChangeDetector.Signature, amount: Int): FrameChangeDetector.Signature {
        val pixels = signature.pixels.map { (it + amount).coerceIn(0, 255) }.toIntArray()
        return FrameChangeDetector.Signature(signature.width, signature.height, pixels)
    }

    @Test
    fun `first frame is kept as a state`() {
        val detector = FrameChangeDetector()
        val decision = detector.onFrame(0, signature(1))
        assertTrue(decision is FrameChangeDetector.Decision.State)
        assertEquals(1, detector.stored.size)
    }

    @Test
    fun `an unchanged screen stores nothing`() {
        val detector = FrameChangeDetector()
        detector.onFrame(0, signature(1))
        val sig = signature(1)
        for (t in 250L..5000L step 250L) {
            val decision = detector.onFrame(t, sig)
            assertTrue(decision is FrameChangeDetector.Decision.Noise, "expected Noise at $t, got $decision")
        }
        assertEquals(1, detector.stored.size)
    }

    @Test
    fun `a settled change keeps a new state only after the settling interval`() {
        val detector = FrameChangeDetector()
        detector.onFrame(0, signature(1))
        val changed = signature(2)
        // The excursion just began: nothing stored yet.
        assertTrue(detector.onFrame(1000, changed) is FrameChangeDetector.Decision.Noise)
        // Only 0 ms of stillness so far: not settled yet.
        assertTrue(detector.onFrame(1500, changed) is FrameChangeDetector.Decision.Noise)
        // 400 ms of stillness: settle into a state.
        val decision = detector.onFrame(1900, changed)
        assertTrue(decision is FrameChangeDetector.Decision.State, "got $decision")
        assertEquals(2, detector.stored.size)
    }

    @Test
    fun `continuous activity keeps one sample per burst interval`() {
        val detector = FrameChangeDetector()
        detector.onFrame(0, signature(1))
        var seed = 1
        var t = 0L
        var samples = 0
        // Keep the screen changing for 5 seconds with a new content every 250 ms.
        for (i in 1..20) {
            t += 250
            seed += 100
            when (val d = detector.onFrame(t, signature(seed))) {
                is FrameChangeDetector.Decision.Sample -> samples++
                else -> Unit
            }
        }
        assertTrue(samples >= 4, "expected at least 4 samples in 5 s of activity, got $samples")
    }

    @Test
    fun `a return to a stored screen is reported as a return`() {
        val detector = FrameChangeDetector(DetectionConfig(anchorWindow = 12))
        val first = signature(1)
        detector.onFrame(0, first)
        val second = signature(2)
        detector.onFrame(1000, second)
        detector.onFrame(1400, second)
        assertTrue(detector.onFrame(1800, second) is FrameChangeDetector.Decision.State)
        val back = detector.onFrame(3000, first)
        assertTrue(back is FrameChangeDetector.Decision.Return, "got $back")
        assertEquals("f000001", (back as FrameChangeDetector.Decision.Return).sameAsFrameId)
        assertEquals(2, detector.stored.size)
    }

    @Test
    fun `tiny regular changes are noise, not content`() {
        val detector = FrameChangeDetector()
        val base = signature(1)
        detector.onFrame(0, base)
        val blink = shifted(base, 6) // below the content threshold
        assertTrue(detector.onFrame(500, blink) is FrameChangeDetector.Decision.Noise)
        assertEquals(1, detector.stored.size)
    }

    @Test
    fun `a short excursion away is a transient and its frames are dropped`() {
        val detector = FrameChangeDetector()
        val first = signature(1)
        detector.onFrame(0, first)
        val excursion = signature(2)
        assertTrue(detector.onFrame(1000, excursion) is FrameChangeDetector.Decision.Noise)
        assertTrue(detector.onFrame(2100, excursion) is FrameChangeDetector.Decision.Noise)
        assertTrue(detector.onFrame(2500, excursion) is FrameChangeDetector.Decision.State)
        assertEquals(2, detector.stored.size)
        val back = detector.onFrame(2800, first)
        assertTrue(back is FrameChangeDetector.Decision.Return, "got $back")
        // The excursion lived about 1.8 s: its frame is retracted.
        assertEquals(listOf("f000002"), detector.retractTransient("f000001", 2800))
        assertEquals(1, detector.stored.size)
    }

    @Test
    fun `excursion duration ignores idle time before the departure`() {
        val detector = FrameChangeDetector()
        val first = signature(1)
        val second = signature(2)
        detector.onFrame(0, first)
        // Screen A stays up for a minute.
        assertTrue(detector.onFrame(30_000, first) is FrameChangeDetector.Decision.Noise)
        // B appears briefly at 60 s and settles.
        assertTrue(detector.onFrame(60_000, second) is FrameChangeDetector.Decision.Noise)
        assertTrue(detector.onFrame(60_400, second) is FrameChangeDetector.Decision.Noise)
        assertTrue(detector.onFrame(60_800, second) is FrameChangeDetector.Decision.State)
        val back = detector.onFrame(62_000, first)
        val decision = back as FrameChangeDetector.Decision.Return
        // Away from A for about 2 s, not the 62 s since A was stored.
        assertEquals(2_000L, decision.awayMs)
        assertEquals(listOf("f000002"), detector.retractTransient("f000001", 62_000))
    }

    @Test
    fun `the settling interval restarts after every resumed change`() {
        val detector = FrameChangeDetector()
        detector.onFrame(0, signature(1))
        val b = signature(2)
        val c = signature(3)
        assertTrue(detector.onFrame(1000, b) is FrameChangeDetector.Decision.Noise)
        assertTrue(detector.onFrame(1100, b) is FrameChangeDetector.Decision.Noise) // still 100 ms
        // A resumed change restarts the stillness clock.
        assertTrue(detector.onFrame(1200, c) is FrameChangeDetector.Decision.Noise)
        assertTrue(detector.onFrame(1450, c) is FrameChangeDetector.Decision.Noise) // still 0 ms
        assertTrue(detector.onFrame(1500, c) is FrameChangeDetector.Decision.Noise) // still 50 ms, not 400
        val decision = detector.onFrame(1850, c)
        assertTrue(decision is FrameChangeDetector.Decision.State, "got $decision")
    }

    @Test
    fun `return away time uses the real departure of the returned-to anchor`() {
        val detector = FrameChangeDetector(DetectionConfig(anchorWindow = 12))
        val a = signature(1)
        val b = signature(2)
        val c = signature(3)
        detector.onFrame(0, a)
        // B excursion: departs A at 60 s, settles as f000002.
        detector.onFrame(60_000, b)
        detector.onFrame(60_400, b)
        assertTrue(detector.onFrame(60_800, b) is FrameChangeDetector.Decision.State)
        // C excursion: departs B at 61 s, settles as f000003.
        detector.onFrame(61_000, c)
        detector.onFrame(61_400, c)
        assertTrue(detector.onFrame(61_800, c) is FrameChangeDetector.Decision.State)
        val back = detector.onFrame(62_000, a)
        val decision = back as FrameChangeDetector.Decision.Return
        // Away from A since 60 s, not since A was stored at t=0.
        assertEquals(2_000L, decision.awayMs)
        assertEquals(listOf("f000002", "f000003"), detector.retractTransient("f000001", 62_000))
    }

    @Test
    fun `a departure is recorded for the screen actually showing after a return`() {
        val detector = FrameChangeDetector()
        val a = signature(1)
        val b = signature(2)
        val c = signature(3)
        detector.onFrame(0, a)
        // Long excursion: departs A at 10 s, stores one burst sample at 11 s.
        detector.onFrame(10_000, b)
        assertTrue(detector.onFrame(11_000, signature(4)) is FrameChangeDetector.Decision.Sample)
        // Returns straight to A at 15 s; the sample lived 4 s, so it stays.
        val firstBack = detector.onFrame(15_000, a)
        assertTrue(firstBack is FrameChangeDetector.Decision.Return)
        assertTrue(detector.retractTransient("f000001", 15_000).isEmpty())
        // New excursion departs A (the screen actually showing) at 20 s,
        // settles as f000003, and returns at 22 s.
        detector.onFrame(20_000, c)
        detector.onFrame(20_400, c)
        assertTrue(detector.onFrame(20_800, c) is FrameChangeDetector.Decision.State)
        val back = detector.onFrame(22_000, a)
        val decision = back as FrameChangeDetector.Decision.Return
        assertEquals(2_000L, decision.awayMs)
        assertEquals(listOf("f000002", "f000003"), detector.retractTransient("f000001", 22_000))
    }

    @Test
    fun `a long excursion is kept even when the screen returns`() {
        val detector = FrameChangeDetector()
        val first = signature(1)
        detector.onFrame(0, first)
        val excursion = signature(2)
        detector.onFrame(1000, excursion)
        detector.onFrame(20000, excursion)
        assertTrue(detector.onFrame(20400, excursion) is FrameChangeDetector.Decision.State)
        val back = detector.onFrame(21000, first)
        assertTrue(back is FrameChangeDetector.Decision.Return)
        assertTrue(detector.retractTransient("f000001", 21000).isEmpty())
        assertEquals(2, detector.stored.size)
    }
}
