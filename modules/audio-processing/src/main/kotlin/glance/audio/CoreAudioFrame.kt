package glance.audio

import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.charset.CharacterCodingException
import java.nio.charset.CodingErrorAction
import kotlin.math.abs

/** Decodes one complete Core binary message. JSON parsing belongs to the application. */
object CoreAudioFrame {
    const val MAX_HEADER_BYTES = 4096
    const val MAX_WAV_BYTES = 10 * 1024 * 1024

    data class Header(
        val sessionId: String,
        val turnId: String,
        val chunkSeq: Long,
        val mimeType: String,
        val sampleRateHz: Int,
        val sampleCount: Long,
        val durationMs: Double,
    )

    /** Owns a copy of mono PCM16LE. Deliberately has no generated toString that prints audio. */
    class Decoded(val header: Header, val pcm: ByteArray)

    /** The caller must not mutate frame during this call. Returned PCM does not alias frame. */
    fun decode(frame: ByteArray, parseHeader: (String) -> Header): Decoded {
        require(frame.size in 4..(4 + MAX_HEADER_BYTES + MAX_WAV_BYTES)) { "Invalid Core audio frame size" }
        val view = ByteBuffer.wrap(frame).order(ByteOrder.BIG_ENDIAN)
        val headerSize = view.getInt(0).toLong() and 0xffffffffL
        require(headerSize in 1..MAX_HEADER_BYTES.toLong() && 4 + headerSize < frame.size) {
            "Invalid Core audio header size"
        }
        val wavStart = 4 + headerSize.toInt()
        val wavSize = frame.size - wavStart
        require(wavSize in 44..MAX_WAV_BYTES) { "Invalid Core WAV size" }
        val json = try {
            Charsets.UTF_8.newDecoder().onMalformedInput(CodingErrorAction.REPORT)
                .onUnmappableCharacter(CodingErrorAction.REPORT)
                .decode(ByteBuffer.wrap(frame, 4, headerSize.toInt())).toString()
        } catch (cause: CharacterCodingException) {
            throw IllegalArgumentException("Core header is not valid UTF-8", cause)
        }
        val header = parseHeader(json)
        require(header.sessionId.length in 1..128 && header.turnId.length in 1..128 &&
            header.chunkSeq in 0..9007199254740991L && header.mimeType == "audio/wav" &&
            header.sampleRateHz in 8000..96000 && header.sampleCount in 1..(MAX_WAV_BYTES / 2).toLong() &&
            header.durationMs.isFinite() && header.durationMs >= 0 &&
            abs(header.durationMs - header.sampleCount * 1000.0 / header.sampleRateHz) <= 0.01
        ) { "Invalid Core audio metadata" }

        view.order(ByteOrder.LITTLE_ENDIAN)
        fun uint32(offset: Int) = view.getInt(offset).toLong() and 0xffffffffL
        fun uint16(offset: Int) = view.getShort(offset).toInt() and 0xffff
        fun tag(offset: Int) = String(frame, offset, 4, Charsets.US_ASCII)
        require(tag(wavStart) == "RIFF" && tag(wavStart + 8) == "WAVE" &&
            uint32(wavStart + 4) + 8 == wavSize.toLong()
        ) { "Invalid or truncated Core RIFF/WAVE" }

        var hasFormat = false
        var dataStart = -1
        var dataSize = 0
        var offset = wavStart + 12
        while (offset < frame.size) {
            require(frame.size - offset >= 8) { "Truncated Core WAV chunk header" }
            val size = uint32(offset + 4)
            val paddedSize = size + size % 2
            require(paddedSize <= frame.size - offset - 8L) { "Invalid Core WAV chunk size" }
            val payload = offset + 8
            when (tag(offset)) {
                "fmt " -> {
                    require(!hasFormat && size >= 16 && uint16(payload) == 1 &&
                        uint16(payload + 2) == 1 && uint32(payload + 4) == header.sampleRateHz.toLong() &&
                        uint32(payload + 8) == header.sampleRateHz * 2L &&
                        uint16(payload + 12) == 2 && uint16(payload + 14) == 16
                    ) { "Invalid or duplicate Core PCM16 mono format" }
                    hasFormat = true
                }
                "data" -> {
                    require(dataStart == -1 && size == header.sampleCount * 2) {
                        "Invalid or duplicate Core WAV sample data"
                    }
                    dataStart = payload
                    dataSize = size.toInt()
                }
            }
            offset += 8 + paddedSize.toInt()
        }
        require(hasFormat && dataStart >= 0) { "Core WAV requires fmt and data chunks" }
        return Decoded(header, frame.copyOfRange(dataStart, dataStart + dataSize))
    }
}
