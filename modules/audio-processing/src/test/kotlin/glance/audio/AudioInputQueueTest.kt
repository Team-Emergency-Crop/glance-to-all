package glance.audio

import java.util.concurrent.CountDownLatch
import java.util.concurrent.ExecutionException
import java.util.concurrent.Executors
import java.util.concurrent.Future
import java.util.concurrent.TimeUnit.SECONDS
import kotlin.test.*

class AudioInputQueueTest {
    private fun frame(value: Int = 0) = ByteArray(Pcm16.FRAME_BYTES) { value.toByte() }
    private val speech = VadDecision(startsSpeech = true, confirmsSpeech = true, endsSpeech = true)

    private class Input(maxOutstandingFrames: Int = 8, infer: (FloatArray) -> VadDecision = { VadDecision() }) {
        val session = AudioInputSession()
        val attempt = session.start(true)!!
        init {
            session.prepared(attempt, object : FrameVad {
                override fun process(samples: FloatArray) = infer(samples)
                override fun reset() = Unit
            })
        }
        val queue = AudioInputQueue(session, attempt, maxOutstandingFrames)
    }

    private fun withWorker(
        queue: AudioInputQueue,
        onEvent: (AudioInputEvent) -> Unit = {},
        block: (Future<*>) -> Unit,
    ) {
        val executor = Executors.newSingleThreadExecutor()
        val result = executor.submit { queue.run(onEvent) }
        try {
            block(result)
        } finally {
            queue.stop()
            executor.shutdownNow()
            assertTrue(executor.awaitTermination(5, SECONDS), "Audio worker did not terminate")
        }
    }

    @Test fun copiedOddSlicesAreFramedInOrderAndDeliveredSerially() {
        val input = Input { speech }
        val expected = listOf(frame(1), frame(2), frame(3))
        val data = byteArrayOf(99) + expected.reduce { a, b -> a + b } + byteArrayOf(88)
        assertTrue(input.queue.offer(data, 1, 511))
        assertTrue(input.queue.offer(data, 512, 1537))
        assertTrue(input.queue.offer(data, 2049, 1024))
        data.fill(0)
        val received = mutableListOf<ByteArray>()
        withWorker(input.queue, { event ->
            if (event is AudioInputEvent.UtteranceReady) {
                received.add(event.pcm)
                if (received.size == 3) input.queue.stop()
            }
        }) { it.get(5, SECONDS) }
        assertEquals(3, received.size)
        expected.zip(received).forEach { (a, b) -> assertContentEquals(a, b) }
        assertNull(input.queue.failure)
        assertEquals(AudioInputSession.State.STOPPING, input.session.state)
    }

    @Test fun overflowRejectsWholeChunkAndDiscardsBufferedAndPartialPcm() {
        val input = Input { fail("Overflowed input must not reach VAD") }
        assertTrue(input.queue.offer(ByteArray(8 * Pcm16.FRAME_BYTES + 1023)))
        assertEquals(8, input.queue.outstandingFrames)
        assertFalse(input.queue.offer(byteArrayOf(1)))
        assertEquals(0, input.queue.outstandingFrames)
        assertIs<AudioInputQueue.OverflowException>(input.queue.failure)
        assertFalse(input.queue.offer(frame()))
        assertFailsWith<AudioInputQueue.OverflowException> { input.queue.run {} }
        assertSame(input.queue.failure, input.session.failure)
        assertTrue(input.session.stopped(input.attempt))
        assertEquals(AudioInputSession.State.ERROR, input.session.state)

        val oversized = Input()
        assertFalse(oversized.queue.offer(ByteArray(9 * Pcm16.FRAME_BYTES)))
        assertEquals(0, oversized.queue.outstandingFrames)
    }

    @Test fun runningInferenceCountsTowardLimitAndItsLateEventsAreSuppressed() {
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        var calls = 0
        val input = Input {
            calls++
            entered.countDown()
            assertTrue(release.await(5, SECONDS))
            speech
        }
        input.queue.offer(frame())
        withWorker(input.queue, { fail("Overflow must suppress late events") }) { result ->
            try {
                assertTrue(entered.await(5, SECONDS))
                assertTrue(input.queue.offer(ByteArray(7 * Pcm16.FRAME_BYTES)))
                assertEquals(8, input.queue.outstandingFrames)
                assertFalse(input.queue.offer(frame()))
            } finally {
                release.countDown()
            }
            val thrown = assertFailsWith<ExecutionException> { result.get(5, SECONDS) }
            assertIs<AudioInputQueue.OverflowException>(thrown.cause)
        }
        assertEquals(1, calls)
        assertEquals(0, input.queue.outstandingFrames)
    }

    @Test fun stopWaitsForRunningInferenceAndDiscardsRemainingEventsAndFrames() {
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        var calls = 0
        val input = Input {
            calls++
            entered.countDown()
            assertTrue(release.await(5, SECONDS))
            speech
        }
        input.queue.offer(frame() + frame() + byteArrayOf(9))
        withWorker(input.queue, { fail("Stopped inference result") }) { result ->
            try {
                assertTrue(entered.await(5, SECONDS))
                input.queue.stop()
                input.queue.stop()
                assertFalse(result.isDone)
                assertFalse(input.queue.offer(frame()))
            } finally {
                release.countDown()
            }
            result.get(5, SECONDS)
        }
        assertEquals(1, calls)
        assertNull(input.session.failure)
        assertTrue(input.session.stopped(input.attempt))
    }

    @Test fun stoppingInEventCallbackSuppressesRestOfSameFrame() {
        var calls = 0
        val input = Input { calls++; speech }
        input.queue.offer(frame() + frame())
        val events = mutableListOf<AudioInputEvent>()
        withWorker(input.queue, {
            events.add(it)
            input.queue.stop()
        }) { it.get(5, SECONDS) }
        assertEquals(listOf<AudioInputEvent>(AudioInputEvent.CandidateStarted), events)
        assertEquals(1, calls)
    }

    @Test fun invalidSliceFailsAttemptButStoppedQueueIgnoresLateInvalidCallbacks() {
        val input = Input()
        assertFalse(input.queue.offer(byteArrayOf(1), 1, Int.MAX_VALUE))
        val failure = assertIs<IllegalArgumentException>(input.queue.failure)
        assertFalse(input.queue.offer(byteArrayOf(), -1, -1))
        assertSame(failure, input.queue.failure)
        assertFailsWith<IllegalArgumentException> { input.queue.run {} }
        assertSame(failure, input.session.failure)
    }

    @Test fun captureFailureWakesWorkerAndKeepsFirstCause() {
        val input = Input()
        val cause = IllegalStateException("capture disconnected")
        withWorker(input.queue) { result ->
            input.queue.fail(cause)
            input.queue.fail(IllegalStateException("late failure"))
            input.queue.stop()
            assertSame(cause, assertFailsWith<ExecutionException> { result.get(5, SECONDS) }.cause)
        }
        assertSame(cause, input.session.failure)
    }

    @Test fun inferenceAndEventConsumerFailuresStopQueueAndSession() {
        for (failInVad in listOf(true, false)) {
            val cause = IllegalStateException("consumer failed")
            val input = Input { if (failInVad) throw cause else speech }
            input.queue.offer(frame() + frame())
            assertSame(cause, assertFailsWith<IllegalStateException> {
                input.queue.run { throw cause }
            })
            assertFalse(input.queue.isOpen)
            assertEquals(0, input.queue.outstandingFrames)
            assertSame(cause, input.session.failure)
        }
    }

    @Test fun idleStopWakesWorkerAndQueueCannotBeRunTwice() {
        val input = Input()
        assertTrue(input.queue.offer(byteArrayOf()))
        assertTrue(input.queue.offer(byteArrayOf(1)))
        withWorker(input.queue) { result ->
            input.queue.stop()
            result.get(5, SECONDS)
        }
        assertFailsWith<IllegalStateException> { input.queue.run {} }
        assertEquals(AudioInputSession.State.STOPPING, input.session.state)
    }

    @Test fun workerInterruptionFailsInputInsteadOfLeavingItRunning() {
        val entered = CountDownLatch(1)
        lateinit var worker: Thread
        val input = Input {
            worker = Thread.currentThread()
            entered.countDown()
            VadDecision()
        }
        input.queue.offer(frame())
        withWorker(input.queue) { result ->
            assertTrue(entered.await(5, SECONDS))
            worker.interrupt()
            assertIs<InterruptedException>(assertFailsWith<ExecutionException> {
                result.get(5, SECONDS)
            }.cause)
        }
        assertFalse(input.queue.isOpen)
        assertIs<InterruptedException>(input.session.failure)
        assertEquals(AudioInputSession.State.STOPPING, input.session.state)
    }

    @Test fun restartUsesFreshQueueAndStaleAttemptCannotStopNewInput() {
        val input = Input { fail("Old audio") }
        input.queue.offer(frame(1) + byteArrayOf(9))
        input.queue.stop()
        input.queue.run {}
        input.session.stopped(input.attempt)
        val fresh = input.session.start(true)!!
        input.session.prepared(fresh, object : FrameVad {
            override fun process(samples: FloatArray) = speech
            override fun reset() = Unit
        })
        assertNull(input.session.stop(input.attempt))
        assertFalse(input.queue.offer(byteArrayOf(), -1, -1))
        val next = AudioInputQueue(input.session, fresh)
        next.offer(frame(2))
        var pcm: ByteArray? = null
        next.run {
            if (it is AudioInputEvent.UtteranceReady) {
                pcm = it.pcm
                next.stop()
            }
        }
        assertContentEquals(frame(2), pcm)
        assertNull(input.session.failure)
    }

    @Test fun configuredLimitAllowsExactCapacityAndStillCountsInference() {
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val input = Input(2) {
            entered.countDown()
            assertTrue(release.await(5, SECONDS))
            speech
        }
        assertTrue(input.queue.offer(frame()))
        withWorker(input.queue, { fail("Overflow must suppress events") }) { result ->
            try {
                assertTrue(entered.await(5, SECONDS))
                assertTrue(input.queue.offer(frame() + ByteArray(1023)))
                assertEquals(2, input.queue.outstandingFrames)
                assertFalse(input.queue.offer(byteArrayOf(1)))
                assertTrue(assertNotNull(input.queue.failure).message!!.contains("2 outstanding frames"))
            } finally { release.countDown() }
            assertIs<AudioInputQueue.OverflowException>(
                assertFailsWith<ExecutionException> { result.get(5, SECONDS) }.cause)
        }
        assertEquals(AudioInputSession.State.STOPPING, input.session.state)
        for (limit in listOf(0, -1)) assertFailsWith<IllegalArgumentException> { Input(limit) }
        assertTrue(Input(10).queue.offer(ByteArray(10 * Pcm16.FRAME_BYTES)))
    }
}
