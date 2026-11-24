package glance.audio

import java.nio.ByteBuffer
import java.nio.ByteOrder

/** Core input format, not a claim about the device's native capture format. */
object Pcm16 {
    const val SAMPLE_RATE_HZ = 16_000
    const val FRAME_SAMPLES = 512
    const val FRAME_BYTES = FRAME_SAMPLES * 2
    const val MAX_UTTERANCE_BYTES = SAMPLE_RATE_HZ * 2 * 15
    const val PRE_SPEECH_FRAMES = 25 // 800 ms at 16 kHz / 512 samples.

    fun toFloatSamples(pcm: ByteArray): FloatArray {
        require(pcm.size % 2 == 0) { "PCM16 must contain whole samples" }
        val input = ByteBuffer.wrap(pcm).order(ByteOrder.LITTLE_ENDIAN)
        return FloatArray(pcm.size / 2) { input.short / 32768f }
    }

    /** For listening to a captured utterance; send raw PCM, not this header, to Core. */
    fun toWav(pcm: ByteArray): ByteArray {
        require(pcm.isNotEmpty() && pcm.size % 2 == 0 && pcm.size <= MAX_UTTERANCE_BYTES) {
            "Expected nonempty PCM16 mono, at most 15 seconds at 16 kHz"
        }
        return ByteBuffer.allocate(44 + pcm.size).order(ByteOrder.LITTLE_ENDIAN).apply {
            put("RIFF".toByteArray(Charsets.US_ASCII))
            putInt(36 + pcm.size)
            put("WAVEfmt ".toByteArray(Charsets.US_ASCII))
            putInt(16)
            putShort(1.toShort()) // PCM
            putShort(1.toShort()) // mono
            putInt(SAMPLE_RATE_HZ)
            putInt(SAMPLE_RATE_HZ * 2)
            putShort(2.toShort())
            putShort(16.toShort())
            put("data".toByteArray(Charsets.US_ASCII))
            putInt(pcm.size)
            put(pcm)
        }.array()
    }
}
