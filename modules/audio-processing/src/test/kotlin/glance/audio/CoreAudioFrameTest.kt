package glance.audio

import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import javax.sound.sampled.AudioFileFormat
import javax.sound.sampled.AudioFormat
import javax.sound.sampled.AudioInputStream
import javax.sound.sampled.AudioSystem
import kotlin.test.*

class CoreAudioFrameTest {
    private val pcm = byteArrayOf(0, -128, -1, -1, 0, 0, -1, 127)
    private val header = CoreAudioFrame.Header("session", "turn", 0, "audio/wav", 24000, 4, 4 * 1000.0 / 24000)
    private val json = """{"session_id":"session","turn_id":"turn","chunk_seq":0,"mime_type":"audio/wav","sample_rate_hz":24000,"sample_count":4,"duration_ms":0.16666666666666666}"""

    // Use the JDK's independent writer for the valid Core-shaped payload.
    private fun wav(rate: Int = 24000): ByteArray {
        val target = ByteArrayOutputStream()
        val format = AudioFormat(rate.toFloat(), 16, 1, true, false)
        AudioInputStream(ByteArrayInputStream(pcm), format, (pcm.size / 2).toLong()).use {
            AudioSystem.write(it, AudioFileFormat.Type.WAVE, target)
        }
        return target.toByteArray()
    }

    private fun packet(wav: ByteArray = wav(), text: ByteArray = json.toByteArray()) =
        ByteBuffer.allocate(4 + text.size + wav.size).order(ByteOrder.BIG_ENDIAN)
            .putInt(text.size).put(text).put(wav).array()

    private fun decode(wav: ByteArray, metadata: CoreAudioFrame.Header = header) =
        CoreAudioFrame.decode(packet(wav)) { metadata }

    private fun chunk(tag: String, data: ByteArray): ByteArray =
        ByteBuffer.allocate(8 + data.size + data.size % 2).order(ByteOrder.LITTLE_ENDIAN)
            .put(tag.toByteArray()).putInt(data.size).put(data).array()

    private fun riff(vararg chunks: ByteArray): ByteArray {
        val bytes = chunks.fold(ByteArray(0)) { a, b -> a + b }
        return ByteBuffer.allocate(12 + bytes.size).order(ByteOrder.LITTLE_ENDIAN)
            .put("RIFF".toByteArray()).putInt(4 + bytes.size).put("WAVE".toByteArray()).put(bytes).array()
    }

    private fun fmt() = chunk("fmt ", wav().copyOfRange(20, 36))
    private fun reject(wav: ByteArray) { assertFailsWith<IllegalArgumentException> { decode(wav) } }

    @Test fun decodesIndependent24kWavAndPreservesSignedPcmWithoutResampling() {
        val bytes = packet()
        var calls = 0
        val decoded = CoreAudioFrame.decode(bytes) {
            calls++
            assertEquals(json, it)
            header
        }
        bytes.fill(0)
        assertEquals(1, calls)
        assertEquals(header, decoded.header)
        assertContentEquals(pcm, decoded.pcm)
        assertFalse(decoded.toString().contains(pcm.contentToString()))
    }

    @Test fun acceptsWebRateRangeAndUsesTheDeclaredOutputRate() {
        for (rate in listOf(8000, 16000, 24000, 96000)) {
            val decoded = decode(wav(rate), header.copy(sampleRateHz = rate, durationMs = 4000.0 / rate))
            assertEquals(rate, decoded.header.sampleRateHz)
            assertContentEquals(pcm, decoded.pcm)
        }
        assertFailsWith<IllegalArgumentException> {
            decode(wav(), header.copy(sampleRateHz = 16000, durationMs = 0.25))
        }
    }

    @Test fun validatesUnsignedBigEndianHeaderLengthBeforeInvokingParser() {
        val inputs = mutableListOf(ByteArray(3), ByteArray(4), packet().copyOf(12))
        for (length in listOf(0, 4097, -1, Int.MIN_VALUE)) {
            inputs.add(packet().apply { ByteBuffer.wrap(this).putInt(length) })
        }
        inputs.add(ByteArray(4 + CoreAudioFrame.MAX_HEADER_BYTES + CoreAudioFrame.MAX_WAV_BYTES + 1))
        for (bytes in inputs) {
            var called = false
            assertFailsWith<IllegalArgumentException> { CoreAudioFrame.decode(bytes) { called = true; header } }
            assertFalse(called)
        }
        val text = "{}" + " ".repeat(CoreAudioFrame.MAX_HEADER_BYTES - 2)
        CoreAudioFrame.decode(packet(text = text.toByteArray())) { assertEquals(text, it); header }
    }

    @Test fun rejectsMalformedUtf8AndPreservesUtf8TextForApplicationParser() {
        assertFailsWith<IllegalArgumentException> {
            CoreAudioFrame.decode(packet(text = byteArrayOf(0xc3.toByte(), 0x28))) { fail("Invalid UTF-8") }
        }
        val text = """{"session_id":"전시-🎨"}"""
        CoreAudioFrame.decode(packet(text = text.toByteArray())) { assertEquals(text, it); header }
        val cause = IllegalArgumentException("JSON parser rejected the header")
        assertSame(cause, assertFailsWith<IllegalArgumentException> { CoreAudioFrame.decode(packet()) { throw cause } })
    }

    @Test fun rejectsInvalidMetadataAndDurationMismatch() {
        val invalid = listOf(
            header.copy(sessionId = ""), header.copy(turnId = "x".repeat(129)),
            header.copy(chunkSeq = -1), header.copy(chunkSeq = 9007199254740992L),
            header.copy(mimeType = "audio/mp3"), header.copy(sampleRateHz = 7999),
            header.copy(sampleRateHz = 96001), header.copy(sampleCount = 0),
            header.copy(sampleCount = Long.MAX_VALUE), header.copy(durationMs = Double.NaN),
            header.copy(durationMs = Double.POSITIVE_INFINITY), header.copy(durationMs = -1.0),
            header.copy(durationMs = header.durationMs + 0.02),
            header.copy(sampleCount = 5, durationMs = 5000.0 / 24000),
        )
        for (value in invalid) assertFailsWith<IllegalArgumentException> { decode(wav(), value) }
        decode(wav(), header.copy(durationMs = header.durationMs + 0.009))
    }

    @Test fun rejectsTruncationRiffLengthMismatchAndWrongContainer() {
        val good = wav()
        for (size in 0 until good.size) reject(good.copyOf(size))
        reject(good + byteArrayOf(0))
        reject(good.copyOf().apply { this[0] = 'X'.code.toByte() })
        reject(good.copyOf().apply { this[8] = 'X'.code.toByte() })
        reject(good.copyOf().apply { ByteBuffer.wrap(this).order(ByteOrder.LITTLE_ENDIAN).putInt(4, -1) })
    }

    @Test fun validatesPcmEncodingChannelsBitsAlignmentAndByteRate() {
        val good = wav()
        for ((offset, value) in listOf(20 to 3, 22 to 2, 32 to 4, 34 to 8)) {
            reject(good.copyOf().apply { ByteBuffer.wrap(this).order(ByteOrder.LITTLE_ENDIAN).putShort(offset, value.toShort()) })
        }
        reject(good.copyOf().apply { ByteBuffer.wrap(this).order(ByteOrder.LITTLE_ENDIAN).putInt(28, 1234) })
        reject(riff(chunk("fmt ", ByteArray(15)), chunk("data", pcm)))
    }

    @Test fun skipsPaddedUnknownChunksAndFindsDataWithoutFixed44ByteOffset() {
        val data = chunk("data", pcm)
        val unknown = chunk("JUNK", byteArrayOf(10, 20, 30))
        val extendedFormat = chunk("fmt ", wav().copyOfRange(20, 36) + byteArrayOf(0, 0))
        for (bytes in listOf(
            riff(unknown, fmt(), chunk("LIST", byteArrayOf()), data),
            riff(data, unknown, extendedFormat),
        )) assertContentEquals(pcm, decode(bytes).pcm)
    }

    @Test fun rejectsMissingOrDuplicateRequiredChunks() {
        val data = chunk("data", pcm)
        for (bytes in listOf(
            riff(fmt(), chunk("JUNK", ByteArray(8))), riff(chunk("JUNK", ByteArray(16)), data),
            riff(fmt(), fmt(), data), riff(fmt(), data, data), riff(fmt(), chunk("data", byteArrayOf())),
            riff(fmt(), chunk("data", byteArrayOf(1))),
        )) reject(bytes)
    }

    @Test fun rejectsUnsignedChunkOverflowTruncatedChunkHeadersAndMissingPadding() {
        val data = chunk("data", pcm)
        val overflow = data.copyOf().apply { ByteBuffer.wrap(this).order(ByteOrder.LITTLE_ENDIAN).putInt(4, -1) }
        reject(riff(fmt(), overflow))
        reject(riff(fmt(), data, "JUNK".toByteArray()))
        reject(riff(fmt(), data, chunk("JUNK", byteArrayOf(1)).dropLast(1).toByteArray()))
    }

    @Test fun enforcesIndividualWavLimitEvenWithSmallJsonHeader() {
        val pcmSize = CoreAudioFrame.MAX_WAV_BYTES - 44
        val large = riff(fmt(), chunk("data", ByteArray(pcmSize)))
        val metadata = header.copy(sampleCount = (pcmSize / 2).toLong(), durationMs = pcmSize * 500.0 / 24000)
        assertEquals(CoreAudioFrame.MAX_WAV_BYTES, large.size)
        assertEquals(pcmSize, decode(large, metadata).pcm.size)
        reject(large + byteArrayOf(0))
    }
}
