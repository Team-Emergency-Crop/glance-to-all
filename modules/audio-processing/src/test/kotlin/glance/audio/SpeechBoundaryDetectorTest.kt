package glance.audio

import kotlin.test.*

class SpeechBoundaryDetectorTest {
    @Test fun confirmsOnTwelfthPositiveFrameAndEndsOnFortyThirdQuietFrame() {
        val detector = SpeechBoundaryDetector()
        assertEquals(VadDecision(startsSpeech = true), detector.process(0.3))
        repeat(10) { assertEquals(VadDecision(), detector.process(0.8)) }
        assertEquals(VadDecision(confirmsSpeech = true), detector.process(0.8))
        repeat(5) { assertEquals(VadDecision(), detector.process(0.8)) }
        repeat(42) { assertEquals(VadDecision(), detector.process(0.1)) }
        assertEquals(VadDecision(endsSpeech = true), detector.process(0.1))
        assertEquals(VadDecision(), detector.process(0.1))
    }

    @Test fun grayBandNeitherIncrementsNorResetsQuietCounter() {
        val detector = SpeechBoundaryDetector()
        detector.process(0.9)
        repeat(42) { detector.process(0.0) }
        repeat(100) { assertEquals(VadDecision(), detector.process(0.25)) }
        assertEquals(VadDecision(endsSpeech = true), detector.process(0.249))
    }

    @Test fun positiveFrameResetsQuietCounterAndSpeechCountIsNotConsecutive() {
        val detector = SpeechBoundaryDetector()
        detector.process(0.3)
        repeat(10) {
            repeat(42) { assertFalse(detector.process(0.0).endsSpeech) }
            assertFalse(detector.process(0.3).confirmsSpeech)
        }
        assertTrue(detector.process(0.3).confirmsSpeech)
        repeat(42) { assertFalse(detector.process(0.0).endsSpeech) }
        assertTrue(detector.process(0.0).endsSpeech)
    }

    @Test fun shortSpeechEndsWithoutConfirmationAndBufferDiscardsIt() {
        val detector = SpeechBoundaryDetector()
        val processor = AudioInputProcessor(object : FrameVad {
            override fun process(samples: FloatArray) = detector.process(if (samples[0] > 0) 0.9 else 0.0)
            override fun reset() = detector.reset()
        })
        assertEquals(listOf(AudioInputEvent.CandidateStarted), processor.process(ByteArray(1024) { 1 }))
        repeat(42) { assertTrue(processor.process(ByteArray(1024)).isEmpty()) }
        assertEquals(listOf(AudioInputEvent.Discarded(AudioInputEvent.Reason.TOO_SHORT, false)),
            processor.process(ByteArray(1024)))
    }

    @Test fun resetDropsCountersAndInvalidProbabilitiesDoNotChangeState() {
        val detector = SpeechBoundaryDetector()
        repeat(11) { detector.process(0.9) }
        for (invalid in listOf(Double.NaN, Double.POSITIVE_INFINITY, -0.1, 1.1)) {
            assertFailsWith<IllegalArgumentException> { detector.process(invalid) }
        }
        assertTrue(detector.process(0.9).confirmsSpeech)
        detector.reset()
        assertEquals(VadDecision(startsSpeech = true), detector.process(0.9))
    }
}
