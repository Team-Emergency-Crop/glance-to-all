package glance.audio

import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.ExecutionException
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit.SECONDS
import kotlin.test.*

class AudioInputFlowTest {
    @Test fun timeoutDuringInferenceClosesUnsubmittedSpeechAndRetryRejectsAllOldInput() {
        var now = 0L
        val guard = AudioInputWatchdog(100, 50, 30) { now }
        val input = AudioInputSession()
        val old = input.start(true)!!
        val receiver = AudioReceiver()
        val speech = SpeechInput(receiver).apply { connect("session") }
        val confirmed = CountDownLatch(1)
        val inferring = CountDownLatch(1)
        val release = CountDownLatch(1)
        var calls = 0
        guard.start(old)
        input.prepared(old, object : FrameVad {
            override fun process(samples: FloatArray): VadDecision {
                if (++calls == 1) return VadDecision(startsSpeech = true, confirmsSpeech = true)
                inferring.countDown()
                check(release.await(5, SECONDS))
                return VadDecision(endsSpeech = true)
            }
            override fun reset() = Unit
        })
        guard.prepared(old)
        speech.startInput(old)
        val queue = AudioInputQueue(input, old)
        val actions = CopyOnWriteArrayList<SpeechInput.Action>()
        val worker = Executors.newSingleThreadExecutor()
        try {
            val running = worker.submit {
                queue.run { event ->
                    actions.addAll(speech.accept(old, event))
                    if (event == AudioInputEvent.SpeechConfirmed) confirmed.countDown()
                }
            }
            guard.pcmReceived(old, Pcm16.FRAME_BYTES)
            queue.offer(ByteArray(Pcm16.FRAME_BYTES))
            assertTrue(confirmed.await(5, SECONDS))
            val oldId = actions.filterIsInstance<SpeechInput.Action.SpeechStart>().single().clientUtteranceId
            now = 10_000_000
            guard.pcmReceived(old, Pcm16.FRAME_BYTES)
            queue.offer(ByteArray(Pcm16.FRAME_BYTES))
            assertTrue(inferring.await(5, SECONDS))
            now = 40_000_000
            val timeout = assertNotNull(guard.check(old))
            assertEquals(AudioInputWatchdog.Stage.PCM_GAP, timeout.stage)
            queue.fail(timeout)
            actions.addAll(speech.stopInput(old))
            assertEquals(listOf(SpeechInput.Action.SpeechMisfire(oldId)),
                actions.filterIsInstance<SpeechInput.Action.SpeechMisfire>())
            assertNull(input.start(true)) // A timeout does not mean native cleanup has finished.
            assertFalse(queue.offer(ByteArray(Pcm16.FRAME_BYTES)))
            release.countDown()
            assertSame(timeout, assertFailsWith<ExecutionException> { running.get(5, SECONDS) }.cause)
            assertSame(timeout, input.failure)
            assertEquals(AudioInputSession.State.STOPPING, input.state)
            assertTrue(actions.none { it is SpeechInput.Action.SubmitSpeech })
            assertTrue(input.stopped(old))
            assertEquals(AudioInputSession.State.ERROR, input.state)

            val fresh = input.start(true)!!
            assertTrue(guard.start(fresh))
            assertFalse(guard.prepared(old))
            assertFalse(guard.pcmReceived(old, Pcm16.FRAME_BYTES))
            assertNull(guard.check(old))
            input.prepared(fresh, object : FrameVad {
                override fun process(samples: FloatArray) =
                    VadDecision(startsSpeech = true, confirmsSpeech = true, endsSpeech = true)
                override fun reset() = Unit
            })
            guard.prepared(fresh)
            assertTrue(speech.startInput(fresh))
            assertTrue(speech.accept(old, AudioInputEvent.SpeechConfirmed).isEmpty())
            val next = AudioInputQueue(input, fresh)
            val pcm = ByteArray(Pcm16.FRAME_BYTES) { it.toByte() }
            guard.pcmReceived(fresh, 317)
            assertTrue(next.offer(pcm, 0, 317))
            guard.pcmReceived(fresh, pcm.size - 317)
            assertTrue(next.offer(pcm, 317, pcm.size - 317))
            worker.submit {
                next.run { event ->
                    actions.addAll(speech.accept(fresh, event))
                    if (event is AudioInputEvent.UtteranceReady) next.stop()
                }
            }.get(5, SECONDS)
            val submission = actions.filterIsInstance<SpeechInput.Action.SubmitSpeech>().single()
            val newId = actions.filterIsInstance<SpeechInput.Action.SpeechStart>().last().clientUtteranceId
            assertNotEquals(oldId, newId)
            assertEquals(newId, submission.clientUtteranceId)
            assertContentEquals(pcm, submission.pcm)
            assertEquals(pcm.size, submission.byteLength)
            assertTrue(actions.indexOfLast { it is SpeechInput.Action.SpeechStart } < actions.indexOf(submission))
            guard.stop(fresh)
            input.stopped(fresh)
        } finally {
            release.countDown()
            queue.stop()
            worker.shutdownNow()
            assertTrue(worker.awaitTermination(5, SECONDS))
        }
    }

    @Test fun inputTimeoutPreservesSubmittedAnswerUntilItsActualPlaybackCallback() {
        var now = 0L
        val guard = AudioInputWatchdog(100, 50, 30) { now }
        val input = AudioInputSession()
        val attempt = input.start(true)!!
        val receiver = AudioReceiver()
        val speech = SpeechInput(receiver).apply { connect("session") }
        guard.start(attempt)
        input.prepared(attempt, object : FrameVad {
            override fun process(samples: FloatArray) =
                VadDecision(startsSpeech = true, confirmsSpeech = true, endsSpeech = true)
            override fun reset() = Unit
        })
        guard.prepared(attempt)
        speech.startInput(attempt)
        val queue = AudioInputQueue(input, attempt)
        val submitted = CountDownLatch(1)
        val actions = CopyOnWriteArrayList<SpeechInput.Action>()
        val worker = Executors.newSingleThreadExecutor()
        try {
            val running = worker.submit {
                queue.run { event ->
                    actions.addAll(speech.accept(attempt, event))
                    if (event is AudioInputEvent.UtteranceReady) submitted.countDown()
                }
            }
            guard.pcmReceived(attempt, Pcm16.FRAME_BYTES)
            queue.offer(ByteArray(Pcm16.FRAME_BYTES))
            assertTrue(submitted.await(5, SECONDS))
            val submission = actions.filterIsInstance<SpeechInput.Action.SubmitSpeech>().single()
            val turn = AudioReceiver.Turn("session", "answer")
            assertTrue(speech.turnStarted(turn, submission.clientUtteranceId))
            val header = CoreAudioFrame.Header("session", "answer", 0, "audio/wav", 24000, 2, 2 * 1000.0 / 24000)
            assertEquals(AudioReceiver.ReceiveResult.ACCEPTED,
                receiver.receive(CoreAudioFrame.Decoded(header, ByteArray(4))))
            val chunk = assertNotNull(receiver.takeNext())
            now = 30_000_000
            val timeout = assertNotNull(guard.check(attempt))
            queue.fail(timeout)
            assertSame(timeout, assertFailsWith<ExecutionException> { running.get(5, SECONDS) }.cause)
            assertTrue(speech.stopInput(attempt).isEmpty())
            input.stopped(attempt)
            assertEquals("session", speech.snapshot.sessionId)
            assertEquals(SpeechInput.State.SUBMITTED, speech.snapshot.state)
            assertTrue(speech.turnEnded(turn, 1).isEmpty())
            assertEquals(AudioReceiver.State.DRAINING, receiver.snapshot.state)
            assertTrue(speech.observePlayback().isEmpty())
            receiver.playbackEnded(chunk) // Fake driver completion, not proof of audible device playback.
            assertEquals(listOf(SpeechInput.Action.PlaybackEnd(turn)), speech.observePlayback())
            assertTrue(speech.observePlayback().isEmpty())
        } finally {
            queue.stop()
            worker.shutdownNow()
            assertTrue(worker.awaitTermination(5, SECONDS))
        }
    }
}
