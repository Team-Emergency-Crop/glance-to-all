package glance.audio

import kotlin.test.*

class AudioInputSessionTest {
    private fun frame(value: Int = 0) = ByteArray(Pcm16.FRAME_BYTES) { value.toByte() }
    private class FakeVad : FrameVad {
        var calls = 0
        var resets = 0
        var broken = false
        var decision = VadDecision()
        override fun process(samples: FloatArray): VadDecision {
            calls++
            check(!broken) { "inference failed" }
            return decision
        }
        override fun reset() { resets++ }
    }

    @Test fun readinessPreparationAndFirstCompletePcmAreDifferentStates() {
        val session = AudioInputSession()
        assertNull(session.start(false))
        assertEquals(AudioInputSession.State.IDLE, session.state)
        val attempt = assertNotNull(session.start(true))
        assertEquals(AudioInputSession.State.STARTING, session.state)
        assertNull(session.start(true))
        session.accept(attempt, frame()) { fail("Not prepared") }
        val vad = FakeVad()
        assertTrue(session.prepared(attempt, vad))
        assertFalse(session.prepared(attempt, FakeVad()))
        assertEquals(AudioInputSession.State.AWAITING_PCM, session.state)
        session.accept(attempt, byteArrayOf(1)) {}
        assertEquals(AudioInputSession.State.AWAITING_PCM, session.state)
        session.accept(attempt, ByteArray(1023)) {}
        assertEquals(AudioInputSession.State.RUNNING, session.state)
        assertEquals(1, vad.calls)
    }

    @Test fun stopDuringPreparationRejectsLateResourcesAndWaitsForCleanup() {
        val session = AudioInputSession()
        val attempt = assertNotNull(session.start(true))
        assertSame(attempt, session.stop())
        assertSame(attempt, session.stop())
        assertNull(session.start(true))
        assertFalse(session.prepared(attempt, FakeVad()))
        session.accept(attempt, frame()) { fail("Stopped input") }
        assertTrue(session.stopped(attempt))
        assertFalse(session.stopped(attempt))
        assertEquals(AudioInputSession.State.IDLE, session.state)
        assertNotNull(session.start(true))
    }

    @Test fun restartDropsPreRollPartialFramesAndRejectsOldCallbacks() {
        val session = AudioInputSession()
        val old = assertNotNull(session.start(true))
        val oldVad = FakeVad()
        session.prepared(old, oldVad)
        session.accept(old, frame(1) + byteArrayOf(9)) {}
        session.stop()
        session.stopped(old)
        val fresh = assertNotNull(session.start(true))
        assertNotSame(old, fresh)
        val freshVad = FakeVad().apply {
            decision = VadDecision(startsSpeech = true, confirmsSpeech = true, endsSpeech = true)
        }
        session.prepared(fresh, freshVad)
        assertFalse(session.prepared(old, oldVad))
        assertFalse(session.fail(old, IllegalStateException("late error")))
        assertFalse(session.stopped(old, IllegalStateException("late cleanup")))
        session.accept(old, byteArrayOf(), -1, -1) { fail("Stale PCM") }
        val events = mutableListOf<AudioInputEvent>()
        session.accept(fresh, frame(2), onEvent = events::add)
        assertEquals(1, oldVad.calls)
        assertEquals(1, freshVad.calls)
        assertContentEquals(frame(2), assertIs<AudioInputEvent.UtteranceReady>(events.last()).pcm)
        assertNull(session.failure)
    }

    @Test fun staleVadCannotBeAdoptedWhileTheNextAttemptIsStarting() {
        val session = AudioInputSession()
        val old = assertNotNull(session.start(true))
        session.stop()
        session.stopped(old)
        val fresh = assertNotNull(session.start(true))
        val oldVad = FakeVad()
        assertFalse(session.prepared(old, oldVad)) // Model loading that outlived its attempt.
        assertEquals(AudioInputSession.State.STARTING, session.state)
        val freshVad = FakeVad()
        assertTrue(session.prepared(fresh, freshVad))
        session.accept(fresh, frame()) {}
        assertEquals(0, oldVad.calls)
        assertEquals(1, freshVad.calls)
    }

    @Test fun staleCleanupCannotReleaseAnAttemptThatIsStillStopping() {
        val session = AudioInputSession()
        val old = assertNotNull(session.start(true))
        session.stop()
        session.stopped(old)
        val fresh = assertNotNull(session.start(true))
        session.stop()
        assertFalse(session.stopped(old))
        assertEquals(AudioInputSession.State.STOPPING, session.state)
        assertNull(session.start(true))
        assertTrue(session.stopped(fresh))
        assertEquals(AudioInputSession.State.IDLE, session.state)
    }

    @Test fun cleanupAcknowledgementWithoutStopDoesNotEndRunningInput() {
        val session = AudioInputSession()
        val attempt = assertNotNull(session.start(true))
        assertFalse(session.stopped(attempt))
        assertEquals(AudioInputSession.State.STARTING, session.state)
        val vad = FakeVad()
        session.prepared(attempt, vad)
        session.accept(attempt, frame()) {}
        assertFalse(session.stopped(attempt))
        assertEquals(AudioInputSession.State.RUNNING, session.state)
        assertNull(session.start(true))
        session.accept(attempt, frame()) {}
        assertEquals(2, vad.calls)
    }

    @Test fun lateFailureDoesNotTurnNormalStopIntoErrorOrReplaceTheFirstCause() {
        val session = AudioInputSession()
        val normal = assertNotNull(session.start(true))
        session.stop()
        assertFalse(session.fail(normal, IllegalStateException("late capture error")))
        assertNull(session.failure)
        session.stopped(normal)
        assertEquals(AudioInputSession.State.IDLE, session.state)

        val failed = assertNotNull(session.start(true))
        val first = IllegalStateException("first cause")
        assertTrue(session.fail(failed, first))
        assertFalse(session.fail(failed, IllegalStateException("second cause")))
        assertSame(first, session.failure)
        session.stopped(failed)
        assertEquals(AudioInputSession.State.ERROR, session.state)
    }

    @Test fun stopDiscardsConfirmedSpeechInsteadOfSubmittingItOnRestart() {
        val session = AudioInputSession()
        val old = assertNotNull(session.start(true))
        val vad = FakeVad().apply { decision = VadDecision(startsSpeech = true, confirmsSpeech = true) }
        session.prepared(old, vad)
        session.accept(old, frame(1)) {}
        session.stop()
        session.stopped(old)
        val fresh = assertNotNull(session.start(true))
        val nextVad = FakeVad().apply { decision = VadDecision(endsSpeech = true) }
        session.prepared(fresh, nextVad)
        session.accept(fresh, frame(2)) { fail("No old speech may finish") }
        nextVad.decision = VadDecision(startsSpeech = true, confirmsSpeech = true, endsSpeech = true)
        val events = mutableListOf<AudioInputEvent>()
        session.accept(fresh, frame(3), onEvent = events::add)
        assertContentEquals(frame(2) + frame(3), assertIs<AudioInputEvent.UtteranceReady>(events.last()).pcm)
    }

    @Test fun stopInsideEventDeliverySuppressesRemainingEventsAndQueuedFrames() {
        val session = AudioInputSession()
        val attempt = assertNotNull(session.start(true))
        val vad = FakeVad().apply {
            decision = VadDecision(startsSpeech = true, confirmsSpeech = true, endsSpeech = true)
        }
        session.prepared(attempt, vad)
        val events = mutableListOf<AudioInputEvent>()
        session.accept(attempt, frame(1) + frame(2)) {
            events.add(it)
            session.stop()
        }
        assertEquals(listOf<AudioInputEvent>(AudioInputEvent.CandidateStarted), events)
        assertEquals(1, vad.calls)
        assertEquals(AudioInputSession.State.STOPPING, session.state)
    }

    @Test fun inferenceErrorWaitsForCleanupThenAllowsExplicitRecovery() {
        val session = AudioInputSession()
        val attempt = assertNotNull(session.start(true))
        val vad = FakeVad().apply { broken = true }
        session.prepared(attempt, vad)
        val error = assertFailsWith<IllegalStateException> {
            session.accept(attempt, frame()) { fail("Failed PCM") }
        }
        assertSame(error, session.failure)
        assertEquals(AudioInputSession.State.STOPPING, session.state)
        assertNull(session.start(true))
        session.accept(attempt, frame()) { fail("Failed input") }
        assertEquals(1, vad.calls)
        session.stopped(attempt)
        assertEquals(AudioInputSession.State.ERROR, session.state)
        assertNotNull(session.start(true))
        assertNull(session.failure)
    }

    @Test fun failedPreparationCanRecoverButFailedCleanupBlocksRestart() {
        val session = AudioInputSession()
        val attempt = assertNotNull(session.start(true))
        val error = IllegalStateException("permission denied")
        assertTrue(session.fail(attempt, error))
        session.stopped(attempt)
        assertEquals(AudioInputSession.State.ERROR, session.state)
        val next = assertNotNull(session.start(true))
        session.stop()
        val cleanup = IllegalStateException("capture may still be active")
        session.stopped(next, cleanup)
        assertSame(cleanup, session.failure)
        assertEquals(AudioInputSession.State.BLOCKED, session.state)
        assertNull(session.start(true))
    }

    @Test fun invalidPcmAndConsumerErrorsBothStopTheInput() {
        for (invalid in listOf(true, false)) {
            val session = AudioInputSession()
            val attempt = assertNotNull(session.start(true))
            val vad = FakeVad().apply { decision = VadDecision(startsSpeech = true) }
            session.prepared(attempt, vad)
            assertFailsWith<IllegalArgumentException> {
                if (invalid) session.accept(attempt, byteArrayOf(1), 0, 2) {}
                else session.accept(attempt, frame()) { throw IllegalArgumentException("send failed") }
            }
            assertEquals(AudioInputSession.State.STOPPING, session.state)
            assertEquals(if (invalid) 0 else 1, vad.calls)
        }
    }

    @Test fun utteranceLimitResetsVadWithoutStoppingCapture() {
        val session = AudioInputSession()
        val attempt = assertNotNull(session.start(true))
        val vad = FakeVad().apply { decision = VadDecision(startsSpeech = true, confirmsSpeech = true) }
        session.prepared(attempt, vad)
        session.accept(attempt, frame()) {}
        vad.decision = VadDecision()
        repeat(467) { session.accept(attempt, frame()) {} }
        val events = mutableListOf<AudioInputEvent>()
        session.accept(attempt, frame(), onEvent = events::add)
        assertEquals(listOf<AudioInputEvent>(AudioInputEvent.Discarded(AudioInputEvent.Reason.LIMIT, true)), events)
        assertEquals(1, vad.resets)
        assertEquals(AudioInputSession.State.RUNNING, session.state)
        assertNull(session.failure)
    }
}
