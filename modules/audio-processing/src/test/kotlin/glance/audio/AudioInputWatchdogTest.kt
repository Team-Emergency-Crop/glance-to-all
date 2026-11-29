package glance.audio

import kotlin.test.*

class AudioInputWatchdogTest {
    private var now = 0L
    private fun advance(ms: Long) { now += ms * 1_000_000 }
    private fun watchdog() = AudioInputWatchdog(100, 50, 30) { now }
    private fun attempt() = AudioInputSession().start(true)!!

    @Test fun preparationExpiresAtTheLimitOnceAndCannotBeRevivedByALateModel() {
        val guard = watchdog()
        val attempt = attempt()
        assertTrue(guard.start(attempt))
        advance(99)
        assertNull(guard.check(attempt))
        advance(1)
        assertFalse(guard.prepared(attempt))
        assertFalse(guard.pcmReceived(attempt, Pcm16.FRAME_BYTES))
        assertEquals(AudioInputWatchdog.Stage.PREPARING, assertNotNull(guard.check(attempt)).stage)
        assertNull(guard.check(attempt))
    }

    @Test fun emptyAndIncompleteChunksDoNotExtendTheFirstFrameDeadline() {
        val guard = watchdog()
        val attempt = attempt()
        guard.start(attempt)
        advance(80)
        assertTrue(guard.prepared(attempt))
        advance(49)
        assertTrue(guard.pcmReceived(attempt, 0))
        assertTrue(guard.pcmReceived(attempt, 1023))
        assertNull(guard.check(attempt))
        advance(1)
        assertFalse(guard.pcmReceived(attempt, 1))
        assertEquals(AudioInputWatchdog.Stage.FIRST_PCM, assertNotNull(guard.check(attempt)).stage)
    }

    @Test fun variableOddChunksAndSilentFramesKeepCaptureAliveUntilACompleteFrameIsMissing() {
        val guard = watchdog()
        val attempt = attempt()
        guard.start(attempt)
        guard.prepared(attempt)
        advance(49)
        guard.pcmReceived(attempt, 1)
        guard.pcmReceived(attempt, 1023)
        repeat(10) {
            advance(29)
            assertNull(guard.check(attempt))
            assertTrue(guard.pcmReceived(attempt, Pcm16.FRAME_BYTES)) // Silence is still PCM.
        }
        advance(29)
        guard.pcmReceived(attempt, 1023)
        advance(1)
        assertEquals(AudioInputWatchdog.Stage.PCM_GAP, assertNotNull(guard.check(attempt)).stage)
    }

    @Test fun oldCallbacksAndTimersCannotAffectTheRetryOrResetItsPartialFrame() {
        val guard = watchdog()
        val old = attempt()
        val fresh = attempt()
        guard.start(old)
        assertFalse(guard.start(fresh))
        assertTrue(guard.stop(old))
        assertTrue(guard.start(fresh))
        assertFalse(guard.prepared(old))
        assertFalse(guard.pcmReceived(old, -1))
        assertFalse(guard.stop(old))
        advance(99)
        assertNull(guard.check(old))
        assertTrue(guard.prepared(fresh))
        guard.pcmReceived(fresh, 1023)
        advance(50)
        assertEquals(AudioInputWatchdog.Stage.FIRST_PCM, assertNotNull(guard.check(fresh)).stage)
    }

    @Test fun explicitStopCancelsPendingTimeoutAndPcmBeforePreparationIsIgnored() {
        val guard = watchdog()
        val attempt = attempt()
        guard.start(attempt)
        assertFalse(guard.pcmReceived(attempt, Pcm16.FRAME_BYTES))
        advance(100)
        assertTrue(guard.stop(attempt))
        assertNull(guard.check(attempt))
        assertFalse(guard.prepared(attempt))
        assertFalse(guard.stop(attempt))
    }

    @Test fun invalidDurationsAndNegativeCurrentPcmCountsAreRejected() {
        for (invalid in listOf(0L, -1L, Long.MAX_VALUE)) {
            assertFailsWith<IllegalArgumentException> { AudioInputWatchdog(invalid, 50, 30) }
            assertFailsWith<IllegalArgumentException> { AudioInputWatchdog(100, invalid, 30) }
            assertFailsWith<IllegalArgumentException> { AudioInputWatchdog(100, 50, invalid) }
        }
        val guard = watchdog()
        val attempt = attempt()
        guard.start(attempt)
        guard.prepared(attempt)
        assertFailsWith<IllegalArgumentException> { guard.pcmReceived(attempt, -1) }
        assertNull(guard.check(attempt))
    }

    @Test fun elapsedTimeSurvivesMonotonicClockWraparound() {
        now = Long.MAX_VALUE - 10_000_000
        val guard = watchdog()
        val attempt = attempt()
        guard.start(attempt)
        advance(100)
        assertEquals(AudioInputWatchdog.Stage.PREPARING, assertNotNull(guard.check(attempt)).stage)
    }
}
