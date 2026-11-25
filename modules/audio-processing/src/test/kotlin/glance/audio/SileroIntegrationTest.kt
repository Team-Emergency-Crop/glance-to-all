package glance.audio

import java.io.File
import java.security.MessageDigest
import kotlin.math.abs
import kotlin.test.*

class SileroIntegrationTest {
    private val directory get() = File(requireNotNull(System.getProperty("vadReference")))
    private fun model(): ByteArray {
        val bytes = File(requireNotNull(System.getProperty("sileroModel"))).readBytes()
        val hash = MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
        assertEquals(File(directory, "model.sha256").readText().trim(), hash, "Web/native model must match")
        return bytes
    }
    private fun decision(values: List<String>) = VadDecision(values[0] == "1", values[1] == "1", values[2] == "1")

    @Test fun boundariesMatchActualWebFrameProcessor() {
        val detector = SpeechBoundaryDetector()
        val rows = File(directory, "boundary.csv").readLines().drop(1)
        assertTrue(rows.isNotEmpty())
        rows.forEachIndexed { index, row ->
            val fields = row.split(',')
            if (fields[0] == "1") detector.reset()
            assertEquals(decision(fields.drop(2)), detector.process(fields[1].toDouble()), "Boundary frame $index")
        }
    }

    @Test fun nativeProbabilitiesAndDecisionsMatchWebOnRecordedAudio() {
        val pcm = File(directory, "input.pcm").readBytes()
        val rows = File(directory, "inference.csv").readLines().drop(1)
        assertTrue(rows.isNotEmpty())
        assertEquals(pcm.size / 1024, rows.size)
        var confirmed = 0
        var maxError = 0.0
        SileroVad(model()).use { vad ->
            rows.forEachIndexed { index, row ->
                val fields = row.split(',')
                assertEquals(index, fields[0].toInt())
                val samples = Pcm16.toFloatSamples(pcm.copyOfRange(index * 1024, (index + 1) * 1024))
                val actual = vad.process(samples)
                val error = abs(fields[1].toDouble() - assertNotNull(vad.speechProbability))
                maxError = maxOf(maxError, error)
                assertTrue(error < 0.0001, "Inference frame $index differs by $error")
                assertEquals(decision(fields.drop(2)), actual, "Inference boundary $index")
                if (actual.confirmsSpeech) confirmed++
            }
        }
        assertTrue(confirmed > 0, "Use a speech recording, not just silence")
        println("Compared ${rows.size} frames, confirmed=$confirmed, max probability error=$maxError")
    }

    @Test fun resetMatchesFreshModelAndCloseIsIdempotent() {
        val bytes = model()
        val pcm = File(directory, "input.pcm").readBytes()
        val samples = Pcm16.toFloatSamples(pcm.copyOfRange(0, 1024))
        val vad = SileroVad(bytes)
        vad.use {
            repeat(10) { vad.process(FloatArray(512) { 0.1f }) }
            vad.reset()
            assertNull(vad.speechProbability)
            val result = vad.process(samples)
            SileroVad(bytes).use { fresh ->
                assertEquals(fresh.process(samples), result)
                assertEquals(fresh.speechProbability, vad.speechProbability)
            }
            for (invalid in listOf(FloatArray(511), FloatArray(512) { Float.NaN }, FloatArray(512) { 2f })) {
                assertFailsWith<IllegalArgumentException> { vad.process(invalid) }
            }
        }
        vad.close()
        assertFailsWith<IllegalStateException> { vad.process(samples) }
        assertFailsWith<IllegalStateException> { vad.reset() }
    }

    @Test fun resetDuringSpeechStartsANewCandidate() {
        val pcm = File(directory, "input.pcm").readBytes()
        val rows = File(directory, "inference.csv").readLines().drop(1)
        val start = rows.indexOfFirst { it.split(',')[2] == "1" }
        assertTrue(start >= 0, "Use a recording that contains speech")
        fun samples(index: Int) = Pcm16.toFloatSamples(pcm.copyOfRange(index * 1024, (index + 1) * 1024))
        SileroVad(model()).use { vad ->
            for (index in 0..start) vad.process(samples(index))
            vad.reset() // The 15-second cap resets in the middle of speech.
            assertTrue((start + 1 until minOf(start + 43, rows.size)).any { vad.process(samples(it)).startsSpeech },
                "Speech that continues after a reset must be reported as a new candidate")
        }
    }

    @Test fun realModelRunsThroughInputSessionAndProducesPcm() {
        val session = AudioInputSession()
        val attempt = assertNotNull(session.start(true))
        val input = File(directory, "input.pcm").readBytes() + ByteArray(Pcm16.SAMPLE_RATE_HZ * 2 * 2)
        var ready = 0
        SileroVad(model()).use { vad ->
            assertTrue(session.prepared(attempt, vad))
            var offset = 0
            while (offset < input.size) {
                val count = minOf(317, input.size - offset)
                session.accept(attempt, input, offset, count) { event ->
                    if (event is AudioInputEvent.UtteranceReady) {
                        assertTrue(event.pcm.isNotEmpty() && event.pcm.size < Pcm16.MAX_UTTERANCE_BYTES)
                        ready++
                    }
                }
                offset += count
            }
            session.stop()
        }
        session.stopped(attempt)
        assertTrue(ready > 0, "Expected at least one completed short speech")
        assertEquals(AudioInputSession.State.IDLE, session.state)
    }
}
