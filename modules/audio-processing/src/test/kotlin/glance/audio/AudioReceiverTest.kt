package glance.audio

import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import javax.sound.sampled.AudioFileFormat
import javax.sound.sampled.AudioFormat
import javax.sound.sampled.AudioInputStream
import javax.sound.sampled.AudioSystem
import kotlin.test.*

class AudioReceiverTest {
    private val turn = AudioReceiver.Turn("session-1", "turn-1")
    private fun receiver() = AudioReceiver().also { it.connect(turn.sessionId); it.activate(turn) }
    private fun audio(index: Long = 0, ref: AudioReceiver.Turn = turn, bytes: Int = 480,
                      rate: Int = 24000): CoreAudioFrame.Decoded {
        val samples = bytes / 2L
        return CoreAudioFrame.Decoded(CoreAudioFrame.Header(
            ref.sessionId, ref.turnId, index, "audio/wav", rate, samples, samples * 1000.0 / rate,
        ), ByteArray(bytes) { 7 })
    }

    @Test fun serverEndWaitsForActualPlaybackAndReturnsCompletionOnlyOnce() {
        val receiver = receiver()
        assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(audio()))
        val playing = assertNotNull(receiver.takeNext())
        assertEquals(24000, playing.header.sampleRateHz)
        assertNull(receiver.finish(turn, 1))
        assertEquals(AudioReceiver.State.DRAINING, receiver.snapshot.state)
        assertEquals(480L, receiver.snapshot.heldBytes)
        val outcome = assertNotNull(receiver.playbackEnded(playing))
        assertEquals(AudioReceiver.State.COMPLETED, outcome.state)
        assertEquals(turn, outcome.turn)
        assertEquals(0L, receiver.snapshot.heldBytes)
        assertNull(receiver.playbackEnded(playing))
        assertNull(receiver.finish(turn, 1))
    }

    @Test fun temporaryEmptyQueueIsNotCompletionAndCanAcceptMoreAudio() {
        val receiver = receiver()
        receiver.receive(audio())
        assertNull(receiver.playbackEnded(assertNotNull(receiver.takeNext())))
        assertEquals(AudioReceiver.State.RECEIVING, receiver.snapshot.state)
        receiver.receive(audio(1))
        assertNull(receiver.playbackEnded(assertNotNull(receiver.takeNext())))
        assertEquals(AudioReceiver.State.COMPLETED, receiver.finish(turn, 2)?.state)
    }

    @Test fun pausePreservesQueuedAndScheduledPcmAndDefersCompletion() {
        val receiver = receiver()
        receiver.receive(audio())
        val scheduled = assertNotNull(receiver.takeNext())
        assertTrue(receiver.pause(turn))
        assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(audio(1)))
        assertNull(receiver.takeNext())
        assertNull(receiver.finish(turn, 2))
        assertNull(receiver.playbackEnded(scheduled))
        assertEquals(480L, receiver.snapshot.heldBytes)
        assertNull(receiver.resume(turn))
        val last = assertNotNull(receiver.takeNext())
        assertTrue(receiver.pause(turn))
        assertNull(receiver.playbackEnded(last))
        assertEquals(AudioReceiver.State.DRAINING, receiver.snapshot.state)
        assertEquals(AudioReceiver.State.COMPLETED, receiver.resume(turn)?.state)
        assertNull(receiver.resume(turn))
    }

    @Test fun cancellationInvalidatesLateAudioAndPlaybackCallbacks() {
        val receiver = receiver()
        receiver.receive(audio())
        val old = assertNotNull(receiver.takeNext())
        assertEquals(AudioReceiver.State.CANCELLED, receiver.cancel(turn)?.state)
        assertNull(receiver.cancel(turn))
        assertNull(receiver.takeNext())
        assertNull(receiver.playbackEnded(old))
        assertEquals(AudioReceiver.ReceiveResult.CLOSED_TURN, receiver.receive(audio(1)))
        assertFalse(receiver.activate(turn))
        assertEquals(0L, receiver.snapshot.heldBytes)
    }

    @Test fun incomingAudioCannotActivateSessionOrTurn() {
        val receiver = AudioReceiver()
        assertEquals(AudioReceiver.ReceiveResult.NO_TURN, receiver.receive(audio()))
        assertFalse(receiver.activate(turn))
        receiver.connect(turn.sessionId)
        assertEquals(AudioReceiver.ReceiveResult.NO_TURN, receiver.receive(audio()))
        assertEquals(AudioReceiver.State.IDLE, receiver.snapshot.state)
        assertTrue(receiver.activate(turn))
        receiver.receive(audio())
        receiver.connect(turn.sessionId)
        assertFalse(receiver.activate(turn))
        assertEquals(1L, receiver.snapshot.receivedCount)
    }

    @Test fun invalidControlIdsDoNotDestroyCurrentAudio() {
        val receiver = receiver()
        receiver.receive(audio())
        for (id in listOf("", "x".repeat(129))) {
            assertFailsWith<IllegalArgumentException> { receiver.connect(id) }
            assertFailsWith<IllegalArgumentException> { AudioReceiver.Turn(id, "turn") }
            assertFailsWith<IllegalArgumentException> { AudioReceiver.Turn("session", id) }
        }
        assertEquals(turn, receiver.snapshot.turn)
        assertEquals(480L, receiver.snapshot.heldBytes)
    }

    @Test fun staleAudioAndControlEventsCannotChangeReplacementTurn() {
        val receiver = receiver()
        receiver.receive(audio())
        val old = assertNotNull(receiver.takeNext())
        val next = turn.copy(turnId = "turn-2")
        assertTrue(receiver.activate(next))
        assertEquals(AudioReceiver.ReceiveResult.STALE_TURN, receiver.receive(audio()))
        assertEquals(AudioReceiver.ReceiveResult.STALE_TURN,
            receiver.receive(audio(ref = next.copy(sessionId = "old-session"))))
        assertNull(receiver.finish(turn, 1))
        assertNull(receiver.cancel(turn))
        assertNull(receiver.fail(turn))
        assertFalse(receiver.pause(turn))
        assertNull(receiver.resume(turn))
        assertNull(receiver.playbackEnded(old))
        assertNull(receiver.playbackFailed(old))
        assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(audio(ref = next)))
        assertEquals(next, receiver.snapshot.turn)
        assertEquals(1L, receiver.snapshot.receivedCount)
        assertEquals(0L, receiver.snapshot.completedCount)
    }

    @Test fun duplicatesAreIgnoredEvenAfterMoreThanOneQueueOfAudioHasPlayed() {
        val receiver = receiver()
        repeat(300) { index ->
            assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(audio(index.toLong())))
            assertEquals(AudioReceiver.ReceiveResult.DUPLICATE, receiver.receive(audio(index.toLong())))
            assertNull(receiver.playbackEnded(assertNotNull(receiver.takeNext())))
        }
        assertEquals(AudioReceiver.ReceiveResult.DUPLICATE, receiver.receive(audio()))
        assertEquals(300L, receiver.snapshot.receivedCount)
        assertEquals(300L, receiver.snapshot.completedCount)
        assertEquals(0L, receiver.snapshot.heldBytes)
        assertEquals(AudioReceiver.State.COMPLETED, receiver.finish(turn, 300)?.state)
    }

    @Test fun sequenceGapClosesTurnAndDiscardsQueuedAndScheduledPcm() {
        val receiver = receiver()
        receiver.receive(audio())
        val old = assertNotNull(receiver.takeNext())
        receiver.receive(audio(1))
        assertEquals(AudioReceiver.ReceiveResult.OUT_OF_ORDER, receiver.receive(audio(3)))
        assertEquals(AudioReceiver.State.ERROR, receiver.snapshot.state)
        assertEquals(AudioReceiver.Failure.OUT_OF_ORDER, receiver.snapshot.failure)
        assertEquals(0L, receiver.snapshot.heldBytes)
        assertNull(receiver.playbackEnded(old))
        assertNull(receiver.takeNext())
        assertEquals(AudioReceiver.ReceiveResult.CLOSED_TURN, receiver.receive(audio(2)))
        val next = turn.copy(turnId = "recovery")
        assertTrue(receiver.activate(next))
        assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(audio(ref = next)))
        assertNull(receiver.snapshot.failure)
    }

    @Test fun invalidSequenceNumbersAreErrorsBeforeDuplicateChecks() {
        for (index in listOf(-1L, Long.MAX_VALUE)) {
            val receiver = receiver()
            assertEquals(AudioReceiver.ReceiveResult.OUT_OF_ORDER, receiver.receive(audio(index)))
            assertEquals(AudioReceiver.State.ERROR, receiver.snapshot.state)
        }
    }

    @Test fun invalidPcmOrMetadataFailsBeforeEnqueue() {
        val valid = audio()
        val invalid = listOf(
            audio(bytes = 0), audio(bytes = 1), audio(bytes = 3),
            CoreAudioFrame.Decoded(valid.header.copy(sampleCount = Long.MAX_VALUE), valid.pcm),
            CoreAudioFrame.Decoded(valid.header.copy(sampleRateHz = 7999), valid.pcm),
            CoreAudioFrame.Decoded(valid.header.copy(mimeType = "audio/mp3"), valid.pcm),
            CoreAudioFrame.Decoded(valid.header.copy(durationMs = Double.NaN), valid.pcm),
            CoreAudioFrame.Decoded(valid.header.copy(durationMs = Double.POSITIVE_INFINITY), valid.pcm),
            CoreAudioFrame.Decoded(valid.header.copy(durationMs = valid.header.durationMs + 1), valid.pcm),
            audio(bytes = CoreAudioFrame.MAX_WAV_BYTES),
        )
        for (item in invalid) {
            val receiver = receiver()
            assertEquals(AudioReceiver.ReceiveResult.INVALID_AUDIO, receiver.receive(item))
            assertEquals(AudioReceiver.State.ERROR, receiver.snapshot.state)
            assertEquals(0L, receiver.snapshot.heldBytes)
            assertEquals(0L, receiver.snapshot.receivedCount)
        }
    }

    @Test fun queuedAndHandedOffChunksShareTheItemLimitAndOnlyAudibleEndFreesCapacity() {
        val receiver = receiver()
        var first: AudioReceiver.PlaybackChunk? = null
        repeat(AudioReceiver.MAX_ITEMS) { index ->
            assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(audio(index.toLong())))
            if (index % 2 == 0) {
                val scheduled = assertNotNull(receiver.takeNext())
                if (first == null) first = scheduled
            }
        }
        assertEquals(256, receiver.snapshot.queuedCount + receiver.snapshot.inFlightCount)
        assertEquals(256 * 480L, receiver.snapshot.heldBytes)
        assertNull(receiver.playbackEnded(assertNotNull(first)))
        assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(audio(256)))
        assertEquals(AudioReceiver.ReceiveResult.CAPACITY, receiver.receive(audio(257)))
        assertEquals(AudioReceiver.Failure.CAPACITY, receiver.snapshot.failure)
        assertEquals(0L, receiver.snapshot.heldBytes)
    }

    @Test fun exactPcmByteLimitIsAllowedAndExcessFailsEvenWithFewChunks() {
        val receiver = receiver()
        val large = CoreAudioFrame.MAX_WAV_BYTES - 44
        repeat(3) { index ->
            assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(audio(index.toLong(), bytes = large)))
        }
        val remainder = AudioReceiver.MAX_PCM_BYTES - large * 3
        assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(audio(3, bytes = remainder)))
        repeat(4) { assertNotNull(receiver.takeNext()) }
        assertEquals(AudioReceiver.MAX_PCM_BYTES.toLong(), receiver.snapshot.heldBytes)
        assertEquals(AudioReceiver.ReceiveResult.CAPACITY, receiver.receive(audio(4, bytes = 2)))
        assertEquals(AudioReceiver.State.ERROR, receiver.snapshot.state)
        assertEquals(0L, receiver.snapshot.heldBytes)
    }

    @Test fun incorrectServerTotalClosesTurnWithoutCompleting() {
        for (total in listOf(-1L, 0L, 2L, Long.MAX_VALUE)) {
            val receiver = receiver()
            receiver.receive(audio())
            val outcome = assertNotNull(receiver.finish(turn, total))
            assertEquals(AudioReceiver.State.ERROR, outcome.state)
            assertEquals(AudioReceiver.Failure.TOTAL_CHUNKS, outcome.failure)
            assertEquals(0L, receiver.snapshot.heldBytes)
            assertNull(receiver.finish(turn, 1))
        }
    }

    @Test fun zeroChunkOutputCompletesOnceAndCanWaitForResume() {
        val receiver = receiver()
        assertTrue(receiver.pause(turn))
        assertNull(receiver.finish(turn, 0))
        assertEquals(AudioReceiver.State.DRAINING, receiver.snapshot.state)
        assertEquals(AudioReceiver.State.COMPLETED, receiver.resume(turn)?.state)
        assertNull(receiver.finish(turn, 0))
        assertFalse(receiver.pause(turn))
        assertNull(receiver.cancel(turn))
        assertNull(receiver.fail(turn))
        assertNull(receiver.takeNext())
        assertFalse(receiver.activate(turn))
        val next = turn.copy(turnId = "empty")
        receiver.activate(next)
        assertEquals(AudioReceiver.State.COMPLETED, receiver.finish(next, 0)?.state)
        assertEquals(AudioReceiver.ReceiveResult.CLOSED_TURN, receiver.receive(audio(ref = next)))
    }

    @Test fun multipleChunksCanBeScheduledBeforeAnyPlaybackEnd() {
        val receiver = receiver()
        repeat(3) { receiver.receive(audio(it.toLong())) }
        val playing = List(3) { assertNotNull(receiver.takeNext()) }
        assertEquals(listOf(0L, 1L, 2L), playing.map { it.header.chunkSeq })
        assertNull(receiver.takeNext())
        assertEquals(3, receiver.snapshot.inFlightCount)
        assertNull(receiver.finish(turn, 3))
        assertNull(receiver.playbackEnded(playing[0]))
        assertNull(receiver.playbackEnded(playing[0]))
        assertNull(receiver.playbackEnded(playing[1]))
        assertEquals(AudioReceiver.State.COMPLETED, receiver.playbackEnded(playing[2])?.state)
    }

    @Test fun outOfOrderPlaybackEndFailsInsteadOfLeavingAnUnfinishableTurn() {
        val receiver = receiver()
        receiver.receive(audio()); receiver.receive(audio(1))
        val first = assertNotNull(receiver.takeNext())
        val second = assertNotNull(receiver.takeNext())
        val outcome = assertNotNull(receiver.playbackEnded(second))
        assertEquals(AudioReceiver.Failure.PLAYBACK_ORDER, outcome.failure)
        assertEquals(AudioReceiver.State.ERROR, outcome.state)
        assertNull(receiver.playbackEnded(first))
        assertEquals(0L, receiver.snapshot.heldBytes)
    }

    @Test fun currentPlaybackFailureIsTerminalButLateFailureIsIgnored() {
        val receiver = receiver()
        receiver.receive(audio())
        val first = assertNotNull(receiver.takeNext())
        receiver.pause(turn)
        val outcome = assertNotNull(receiver.playbackFailed(first))
        assertEquals(AudioReceiver.State.ERROR, outcome.state)
        assertEquals(AudioReceiver.Failure.PLAYBACK, outcome.failure)
        assertFalse(receiver.snapshot.paused)
        assertNull(receiver.resume(turn))
        assertNull(receiver.playbackFailed(first))
        assertEquals(0L, receiver.snapshot.heldBytes)
    }

    @Test fun errorsWithoutAPlaybackTokenStillCloseTheCurrentTurn() {
        val receiver = receiver()
        receiver.receive(audio())
        assertEquals(AudioReceiver.State.ERROR, receiver.fail(turn)?.state)
        assertNull(receiver.fail(turn))
        assertNull(receiver.takeNext())
        assertEquals(0L, receiver.snapshot.heldBytes)
    }

    @Test fun cancellationWhilePausedCannotBeResumed() {
        val receiver = receiver()
        receiver.receive(audio())
        receiver.pause(turn)
        receiver.cancel(turn)
        assertFalse(receiver.snapshot.paused)
        assertNull(receiver.resume(turn))
        assertNull(receiver.takeNext())
        assertNull(receiver.finish(turn, 1))
    }

    @Test fun disconnectAndReconnectInvalidateTokensEvenIfIdsAreReused() {
        val receiver = receiver()
        receiver.receive(audio())
        val old = assertNotNull(receiver.takeNext())
        receiver.disconnect()
        assertEquals(AudioReceiver.State.IDLE, receiver.snapshot.state)
        assertNull(receiver.snapshot.sessionId)
        assertNull(receiver.snapshot.turn)
        assertEquals(0L, receiver.snapshot.receivedCount)
        assertEquals(AudioReceiver.ReceiveResult.NO_TURN, receiver.receive(audio()))
        receiver.connect(turn.sessionId)
        receiver.activate(turn)
        receiver.receive(audio())
        val current = assertNotNull(receiver.takeNext())
        assertNull(receiver.playbackEnded(old))
        assertNull(receiver.playbackFailed(old))
        assertEquals(480L, receiver.snapshot.heldBytes)
        assertNull(receiver.finish(turn, 1))
        assertEquals(AudioReceiver.State.COMPLETED, receiver.playbackEnded(current)?.state)
    }

    @Test fun receiveCopiesPcmAndSnapshotsContainNoMutableAudio() {
        val receiver = receiver()
        val original = audio(rate = 48000)
        receiver.receive(original)
        original.pcm.fill(99)
        val saved = receiver.snapshot
        assertEquals(480L, saved.heldBytes)
        val chunk = assertNotNull(receiver.takeNext())
        assertEquals(48000, chunk.header.sampleRateHz)
        assertTrue(chunk.pcm.all { it == 7.toByte() })
        assertNotSame(original.pcm, chunk.pcm)
        receiver.cancel(turn)
        assertEquals(AudioReceiver.State.RECEIVING, saved.state)
        assertEquals(480L, saved.heldBytes)
    }

    @Test fun decodedCoreWavFlowsThroughToPlaybackWithOriginalRateAndPcm() {
        val receiver = receiver()
        val expected = audio(bytes = 12000) // First 250ms at Core's 24kHz output rate.
        val wav = ByteArrayOutputStream()
        AudioInputStream(ByteArrayInputStream(expected.pcm), AudioFormat(24000f, 16, 1, true, false),
            expected.header.sampleCount).use { AudioSystem.write(it, AudioFileFormat.Type.WAVE, wav) }
        val json = "{}".toByteArray()
        val packet = ByteBuffer.allocate(4 + json.size + wav.size()).putInt(json.size)
            .put(json).put(wav.toByteArray()).array()
        val decoded = CoreAudioFrame.decode(packet) { expected.header }
        assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(decoded))
        packet.fill(0)
        decoded.pcm.fill(0)
        val chunk = assertNotNull(receiver.takeNext())
        assertEquals(24000, chunk.header.sampleRateHz)
        assertEquals(250.0, chunk.header.durationMs)
        assertContentEquals(expected.pcm, chunk.pcm)
        assertNull(receiver.finish(turn, 1))
        assertEquals(AudioReceiver.State.COMPLETED, receiver.playbackEnded(chunk)?.state)
    }
}
