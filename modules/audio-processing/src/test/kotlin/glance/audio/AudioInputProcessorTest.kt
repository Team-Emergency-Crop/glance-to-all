package glance.audio

import kotlin.test.*

class AudioInputProcessorTest {
    private fun frame(value: Int = 0) = ByteArray(Pcm16.FRAME_BYTES) { value.toByte() }

    private class FakeVad : FrameVad {
        var decision = VadDecision()
        var resets = 0
        var calls = 0
        var failProcess = false
        var failReset = false
        var samples = floatArrayOf()
        override fun process(samples: FloatArray): VadDecision {
            calls++
            this.samples = samples
            check(!failProcess) { "inference failed" }
            return decision
        }
        override fun reset() {
            resets++
            check(!failReset) { "reset failed" }
            decision = VadDecision()
        }
    }

    @Test fun deviceChunksProduceOrderedEventsAndOneCopyOfPreRollAndEndFrame() {
        val vad = FakeVad()
        val processor = AudioInputProcessor(vad)
        val framer = Pcm16Framer()
        val pcm = frame(1) + frame(2) + frame(3) + frame(4)
        val events = mutableListOf<AudioInputEvent>()
        var index = 0
        for (chunk in pcm.toList().chunked(317)) {
            for (part in framer.push(chunk.toByteArray())) {
                vad.decision = when (index++) {
                    1 -> VadDecision(startsSpeech = true)
                    2 -> VadDecision(confirmsSpeech = true)
                    3 -> VadDecision(endsSpeech = true)
                    else -> VadDecision()
                }
                events.addAll(processor.process(part))
            }
        }
        assertEquals(4, vad.calls)
        assertEquals(0, vad.resets)
        assertEquals(3, events.size)
        assertEquals(AudioInputEvent.CandidateStarted, events[0])
        assertEquals(AudioInputEvent.SpeechConfirmed, events[1])
        assertContentEquals(pcm, assertIs<AudioInputEvent.UtteranceReady>(events[2]).pcm)
        assertContentEquals(Pcm16.toFloatSamples(frame(4)), vad.samples)
    }

    @Test fun shortSpeechIsDiscardedAndNextSpeechDoesNotContainItsAudio() {
        val vad = FakeVad()
        val processor = AudioInputProcessor(vad)
        vad.decision = VadDecision(startsSpeech = true, endsSpeech = true)
        assertEquals(listOf(AudioInputEvent.CandidateStarted,
            AudioInputEvent.Discarded(AudioInputEvent.Reason.TOO_SHORT, false)), processor.process(frame(1)))
        vad.decision = VadDecision(startsSpeech = true, confirmsSpeech = true, endsSpeech = true)
        val events = processor.process(frame(2))
        assertEquals(AudioInputEvent.CandidateStarted, events[0])
        assertEquals(AudioInputEvent.SpeechConfirmed, events[1])
        assertContentEquals(frame(2), assertIs<AudioInputEvent.UtteranceReady>(events[2]).pcm)
    }

    @Test fun duplicateConfirmationAndIdleEndDoNotEmitOrEraseHistory() {
        val vad = FakeVad()
        val processor = AudioInputProcessor(vad)
        vad.decision = VadDecision(confirmsSpeech = true, endsSpeech = true)
        assertTrue(processor.process(frame(1)).isEmpty())
        vad.decision = VadDecision(startsSpeech = true, confirmsSpeech = true)
        assertEquals(listOf(AudioInputEvent.CandidateStarted, AudioInputEvent.SpeechConfirmed),
            processor.process(frame(2)))
        vad.decision = VadDecision(confirmsSpeech = true)
        assertTrue(processor.process(frame(3)).isEmpty())
        vad.decision = VadDecision(endsSpeech = true)
        val ready = assertIs<AudioInputEvent.UtteranceReady>(processor.process(frame(4)).single())
        assertContentEquals(frame(1) + frame(2) + frame(3) + frame(4), ready.pcm)
    }

    @Test fun repeatedLimitsSuppressConfirmationAndEndAndResetBeforeTheNextFrame() {
        val vad = FakeVad()
        val processor = AudioInputProcessor(vad)
        for (confirmed in listOf(false, true)) {
            vad.decision = VadDecision(startsSpeech = true, confirmsSpeech = confirmed)
            processor.process(frame(1))
            vad.decision = VadDecision()
            repeat(467) { assertTrue(processor.process(frame(1)).isEmpty()) }
            vad.decision = VadDecision(confirmsSpeech = true, endsSpeech = true)
            assertEquals(listOf(AudioInputEvent.Discarded(AudioInputEvent.Reason.LIMIT, confirmed)),
                processor.process(frame(1)))
            assertEquals(if (confirmed) 2 else 1, vad.resets)
            assertEquals(VadDecision(), vad.decision)
        }
        vad.decision = VadDecision(startsSpeech = true, confirmsSpeech = true, endsSpeech = true)
        val events = processor.process(frame(2))
        assertEquals(3, events.size)
        assertContentEquals(frame(2), assertIs<AudioInputEvent.UtteranceReady>(events.last()).pcm)
    }

    @Test fun preRollCountsTowardsLimitAndLimitFrameIsNotReused() {
        val vad = FakeVad()
        val processor = AudioInputProcessor(vad)
        repeat(25) { processor.process(frame(1)) }
        vad.decision = VadDecision(startsSpeech = true, confirmsSpeech = true)
        processor.process(frame(2))
        vad.decision = VadDecision()
        repeat(442) { assertTrue(processor.process(frame(2)).isEmpty()) }
        assertEquals(listOf(AudioInputEvent.Discarded(AudioInputEvent.Reason.LIMIT, true)),
            processor.process(frame(3)))
        assertTrue(processor.process(frame(4)).isEmpty())
        vad.decision = VadDecision(startsSpeech = true, confirmsSpeech = true, endsSpeech = true)
        val ready = assertIs<AudioInputEvent.UtteranceReady>(processor.process(frame(5)).last())
        assertContentEquals(frame(4) + frame(5), ready.pcm)
    }

    @Test fun invalidFrameDoesNotEnterVadOrCorruptTheCandidate() {
        val vad = FakeVad()
        val processor = AudioInputProcessor(vad)
        vad.decision = VadDecision(startsSpeech = true, confirmsSpeech = true)
        processor.process(frame(1))
        assertFailsWith<IllegalArgumentException> { processor.process(byteArrayOf(0)) }
        assertEquals(1, vad.calls)
        vad.decision = VadDecision(endsSpeech = true)
        assertContentEquals(frame(1) + frame(2),
            assertIs<AudioInputEvent.UtteranceReady>(processor.process(frame(2)).single()).pcm)
    }

    @Test fun inferenceFailurePropagatesAndPreventsPartialSubmissionOrFurtherInference() {
        val vad = FakeVad()
        val processor = AudioInputProcessor(vad)
        vad.decision = VadDecision(startsSpeech = true, confirmsSpeech = true)
        processor.process(frame(1))
        vad.failProcess = true
        assertEquals("inference failed", assertFailsWith<IllegalStateException> { processor.process(frame(2)) }.message)
        vad.failProcess = false
        vad.decision = VadDecision(endsSpeech = true)
        assertFailsWith<IllegalStateException> { processor.process(frame(3)) }
        assertEquals(2, vad.calls)
    }

    @Test fun resetFailurePropagatesAndPreventsContinuingWithStaleVadState() {
        val vad = FakeVad()
        val processor = AudioInputProcessor(vad)
        vad.decision = VadDecision(startsSpeech = true)
        processor.process(frame())
        vad.decision = VadDecision()
        repeat(467) { processor.process(frame()) }
        vad.failReset = true
        assertEquals("reset failed", assertFailsWith<IllegalStateException> { processor.process(frame()) }.message)
        assertFailsWith<IllegalStateException> { processor.process(frame()) }
        assertEquals(469, vad.calls)
        assertEquals(1, vad.resets)
    }
}
