package glance.audio

import kotlin.test.*

class NativeAudioFailureTest {
    @Test fun nativeInferenceFailureStopsQueueAndSessionAndBlocksProcessorReuse() {
        val cause = UnsatisfiedLinkError("native inference unavailable")
        val vad = object : FrameVad {
            override fun process(samples: FloatArray): VadDecision = throw cause
            override fun reset() = Unit
        }
        val processor = AudioInputProcessor(vad)
        val failure = assertFailsWith<IllegalStateException> { processor.process(ByteArray(1024)) }
        assertSame(cause, failure.cause)
        assertFailsWith<IllegalStateException> { processor.process(ByteArray(1024)) }

        val session = AudioInputSession()
        val attempt = session.start(true)!!
        session.prepared(attempt, vad)
        val queue = AudioInputQueue(session, attempt)
        queue.offer(ByteArray(1024))
        val queuedFailure = assertFailsWith<IllegalStateException> { queue.run {} }
        assertSame(cause, queuedFailure.cause)
        assertSame(queuedFailure, session.failure)
        assertFalse(queue.isOpen)
        assertTrue(session.stopped(attempt))
        assertEquals(AudioInputSession.State.ERROR, session.state)
    }

    @Test fun nativeResetFailureDiscardsSpeechAndStopsInput() {
        val cause = NoClassDefFoundError("native reset unavailable")
        var first = true
        val vad = object : FrameVad {
            override fun process(samples: FloatArray) = if (first) {
                first = false
                VadDecision(startsSpeech = true, confirmsSpeech = true)
            } else VadDecision()
            override fun reset(): Unit = throw cause
        }
        val session = AudioInputSession()
        val attempt = session.start(true)!!
        session.prepared(attempt, vad)
        repeat(468) { session.accept(attempt, ByteArray(1024)) {} }
        val failure = assertFailsWith<IllegalStateException> { session.accept(attempt, ByteArray(1024)) {} }
        assertSame(cause, failure.cause)
        assertSame(failure, session.failure)
        assertEquals(AudioInputSession.State.STOPPING, session.state)
    }

    @Test fun nativeInitializationAndReleaseFailuresUseExistingExceptionLifecycle() {
        for (cause in listOf(UnsatisfiedLinkError("load"), NoClassDefFoundError("release"))) {
            val failure = assertFailsWith<IllegalStateException> { vadNativeCall { throw cause } }
            assertSame(cause, failure.cause)
            val session = AudioInputSession()
            val attempt = session.start(true)!!
            session.fail(attempt, failure)
            session.stopped(attempt, if (cause is NoClassDefFoundError) failure else null)
            assertEquals(if (cause is NoClassDefFoundError) AudioInputSession.State.BLOCKED
                else AudioInputSession.State.ERROR, session.state)
        }
    }

    @Test fun readyEventDescriptionContainsLengthWithoutPcmSamples() {
        val event = AudioInputEvent.UtteranceReady(byteArrayOf(12, 34, 56, 78))
        assertEquals("UtteranceReady(byteLength=4)", event.toString())
    }

    @Test fun releaseAttemptsEveryResourceAndKeepsAllFailures() {
        val order = mutableListOf<String>()
        val sessionFailure = IllegalStateException("session close")
        val optionsFailure = UnsatisfiedLinkError("options close")
        val failure = closeVadResources(
            AutoCloseable { order.add("session"); throw sessionFailure },
            AutoCloseable { order.add("options"); throw optionsFailure },
        )
        assertEquals(listOf("session", "options"), order)
        assertSame(sessionFailure, failure)
        assertSame(optionsFailure, assertIs<IllegalStateException>(failure!!.suppressed.single()).cause)
    }
}
