package glance.audio

import java.io.ByteArrayInputStream
import javax.sound.sampled.AudioSystem
import kotlin.random.Random
import kotlin.test.*

class AudioProcessingTest {
    private fun frame(value: Int = 0) = ByteArray(Pcm16.FRAME_BYTES) { value.toByte() }

    @Test fun arbitraryChunkBoundariesPreserveEveryByte() {
        val source = ByteArray(Pcm16.FRAME_BYTES * 7 + 35) { (it % 251).toByte() }
        for (seed in 0..9) {
            val framer = Pcm16Framer()
            val actual = mutableListOf<Byte>()
            val random = Random(seed)
            var offset = 0
            while (offset < source.size) {
                val count = minOf(random.nextInt(1, 2100), source.size - offset)
                val callback = ByteArray(count + 8) { 99 }
                source.copyInto(callback, 3, offset, offset + count)
                for (part in framer.push(callback, 3, count)) actual.addAll(part.toList())
                callback.fill(0) // SDK may reuse its callback buffer immediately.
                offset += count
            }
            assertContentEquals(source.copyOf(Pcm16.FRAME_BYTES * 7), actual.toByteArray())
            assertEquals(35, framer.reset())
            assertEquals(0, framer.pendingByteCount)
        }
    }

    @Test fun invalidSlicesDoNotConsumePartialInput() {
        val framer = Pcm16Framer()
        framer.push(byteArrayOf(0x12))
        for ((offset, length) in listOf(-1 to 1, 0 to -1, 2 to 0, 0 to Int.MAX_VALUE)) {
            assertFailsWith<IllegalArgumentException> { framer.push(byteArrayOf(0), offset, length) }
            assertEquals(1, framer.pendingByteCount)
        }
        val rest = ByteArray(Pcm16.FRAME_BYTES - 1) { 0x34 }
        assertContentEquals(byteArrayOf(0x12) + rest, framer.push(rest).single())
    }

    @Test fun resetSeparatesCaptureAttemptsAndDoesNotPadSilence() {
        val framer = Pcm16Framer()
        assertTrue(framer.push(ByteArray(1023) { 9 }).isEmpty())
        assertEquals(1023, framer.reset())
        assertContentEquals(frame(7), framer.push(frame(7)).single())
        assertEquals(0, framer.reset())
    }

    @Test fun returnedFramesHaveIndependentOwnership() {
        val framer = Pcm16Framer()
        val frames = framer.push(frame(1) + frame(2))
        frames[0].fill(99)
        framer.push(frame(3))
        assertContentEquals(frame(2), frames[1])
    }

    @Test fun signedLittleEndianSamplesAreNormalizedForVad() {
        val pcm = byteArrayOf(0, 0x80.toByte(), -1, -1, 0, 0, -1, 0x7f)
        assertContentEquals(floatArrayOf(-1f, -1f / 32768, 0f, 32767f / 32768), Pcm16.toFloatSamples(pcm))
        assertFailsWith<IllegalArgumentException> { Pcm16.toFloatSamples(byteArrayOf(1)) }
    }

    @Test fun wavIsReadableByAnIndependentReaderWithoutChangingPcm() {
        val pcm = frame(7) + frame(8)
        val wav = Pcm16.toWav(pcm)
        AudioSystem.getAudioInputStream(ByteArrayInputStream(wav)).use { input ->
            assertEquals(16000f, input.format.sampleRate)
            assertEquals(1, input.format.channels)
            assertEquals(16, input.format.sampleSizeInBits)
            assertFalse(input.format.isBigEndian)
            assertEquals((pcm.size / 2).toLong(), input.frameLength)
            val decoded = ByteArray(pcm.size)
            var read = 0
            while (read < decoded.size) {
                val count = input.read(decoded, read, decoded.size - read)
                assertTrue(count > 0)
                read += count
            }
            assertContentEquals(pcm, decoded)
        }
    }

    @Test fun wavRejectsInvalidOrOverlongInput() {
        for (size in listOf(0, 1, Pcm16.MAX_UTTERANCE_BYTES + 2)) {
            assertFailsWith<IllegalArgumentException> { Pcm16.toWav(ByteArray(size)) }
        }
        assertEquals(480044, Pcm16.toWav(ByteArray(480000)).size)
    }

    @Test fun keepsOnlyLast800msAndCopiesFramesBeforeSdkReuse() {
        val buffer = UtteranceBuffer()
        repeat(30) { value ->
            val pcm = frame(value)
            buffer.append(pcm)
            pcm.fill(99)
        }
        buffer.begin()
        buffer.append(frame(30))
        assertTrue(buffer.confirm())
        assertFalse(buffer.confirm())
        buffer.append(frame(31)) // Includes end silence supplied by VAD.
        val expected = (5..31).flatMap { frame(it).toList() }.toByteArray()
        assertContentEquals(expected, buffer.finish())
        assertEquals(UtteranceBuffer.State.IDLE, buffer.state)
        assertNull(buffer.finish())
    }

    @Test fun shortCandidatesNeverProduceSubmitReadyAudio() {
        val buffer = UtteranceBuffer()
        buffer.append(frame(1))
        buffer.begin()
        buffer.append(frame(2))
        assertNull(buffer.finish())
        buffer.begin()
        buffer.append(frame(3))
        assertTrue(buffer.confirm())
        assertContentEquals(frame(3), buffer.finish())
    }

    @Test fun capIncludesPreRollAndNextCandidateNeedsNoEndFromDiscardedSpeech() {
        val buffer = UtteranceBuffer()
        repeat(25) { buffer.append(frame(1)) }
        buffer.begin()
        buffer.append(frame(2))
        buffer.confirm()
        repeat(442) { assertNull(buffer.append(frame(3))) } // 468 complete frames fit.
        assertEquals(479232, buffer.byteCount)
        assertEquals(UtteranceBuffer.LimitExceeded(true), buffer.append(frame(4)))
        assertEquals(0, buffer.byteCount)
        assertEquals(UtteranceBuffer.State.IDLE, buffer.state)
        assertFalse(buffer.confirm())
        // Next frame may start a new VAD candidate, without finish/cancel of the old one.
        buffer.begin()
        buffer.append(frame(6))
        buffer.confirm()
        assertContentEquals(frame(6), buffer.finish())
    }

    @Test fun unconfirmedOverlongCandidateReportsNoOpenedSpeech() {
        val buffer = UtteranceBuffer()
        buffer.begin()
        repeat(468) { assertNull(buffer.append(frame())) }
        assertEquals(UtteranceBuffer.LimitExceeded(false), buffer.append(frame()))
        assertEquals(UtteranceBuffer.State.IDLE, buffer.state)
        assertEquals(0, buffer.byteCount)
        assertNull(buffer.finish())
    }

    @Test fun idleCancelClearsPreRollBeforeTheNextCandidate() {
        val buffer = UtteranceBuffer()
        repeat(25) { buffer.append(frame(1)) }
        buffer.cancel() // No begin(): the history is still populated here.
        buffer.append(frame(2)) // Only post-cancel history may survive.
        buffer.begin()
        buffer.append(frame(3))
        buffer.confirm()
        assertContentEquals(frame(2) + frame(3), buffer.finish())
    }

    @Test fun cancelClearsPartialUtteranceWithoutFinishMaskingTheReset() {
        val buffer = UtteranceBuffer()
        buffer.append(frame(1))
        buffer.begin()
        buffer.append(frame(2))
        buffer.confirm()
        buffer.cancel()
        assertEquals(UtteranceBuffer.State.IDLE, buffer.state)
        assertEquals(0, buffer.byteCount)
        buffer.begin()
        buffer.append(frame(3))
        buffer.confirm()
        assertContentEquals(frame(3), buffer.finish())
    }

    @Test fun repeatedLimitsReleaseTheBufferAndNotifyOncePerCandidate() {
        val buffer = UtteranceBuffer()
        repeat(2) {
            buffer.begin()
            buffer.append(frame(1))
            buffer.confirm()
            repeat(467) { assertNull(buffer.append(frame(1))) }
            assertEquals(UtteranceBuffer.LimitExceeded(true), buffer.append(frame(1)))
            // A trailing end callback on the limit frame must never submit discarded PCM.
            assertNull(buffer.finish())
            assertEquals(0, buffer.byteCount)
            assertEquals(UtteranceBuffer.State.IDLE, buffer.state)
        }
        buffer.append(frame(2))
        buffer.begin()
        buffer.append(frame(3))
        buffer.confirm()
        assertContentEquals(frame(2) + frame(3), buffer.finish())
    }

    @Test fun malformedFramesAndDuplicateStartDoNotOverwriteCandidate() {
        val buffer = UtteranceBuffer()
        buffer.begin()
        buffer.append(frame(1))
        assertFailsWith<IllegalArgumentException> { buffer.append(byteArrayOf(1, 2)) }
        assertFailsWith<IllegalStateException> { buffer.begin() }
        buffer.confirm()
        assertContentEquals(frame(1), buffer.finish())
    }

    @Test fun emptyConfirmedCandidateIsNotSubmitted() {
        val buffer = UtteranceBuffer()
        assertFalse(buffer.confirm())
        buffer.begin()
        buffer.confirm()
        assertNull(buffer.finish())
    }

    @Test fun fakeDeviceChunksCanDriveTheWholeInputPath() {
        val input = frame(1) + frame(2) + frame(3) + frame(0)
        val framer = Pcm16Framer()
        val buffer = UtteranceBuffer()
        var index = 0
        var submitted: ByteArray? = null
        for (chunk in input.toList().chunked(317)) {
            for (pcm in framer.push(chunk.toByteArray())) {
                if (index == 1) buffer.begin() // Simulated VAD candidate start.
                assertNull(buffer.append(pcm))
                if (index == 2) buffer.confirm()
                if (index == 3) submitted = buffer.finish()
                index++
            }
        }
        assertEquals(4, index)
        assertContentEquals(input, submitted)
        assertEquals(0, framer.pendingByteCount)
    }
}
