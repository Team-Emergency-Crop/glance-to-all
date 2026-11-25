package glance.audio

/** Single-threaded. Accepts only an already verified 16 kHz mono PCM16LE stream. */
class Pcm16Framer {
    private val pending = ByteArray(Pcm16.FRAME_BYTES)
    var pendingByteCount: Int = 0
        private set

    /** Copies the valid slice. Odd chunk boundaries are allowed, including inside a sample. */
    fun push(data: ByteArray, offset: Int = 0, length: Int = data.size - offset): List<ByteArray> {
        require(offset >= 0 && length >= 0 && offset <= data.size && length <= data.size - offset) {
            "Invalid PCM slice"
        }
        val frames = mutableListOf<ByteArray>()
        var cursor = offset
        val end = offset + length
        while (cursor < end) {
            val count = minOf(end - cursor, pending.size - pendingByteCount)
            data.copyInto(pending, pendingByteCount, cursor, cursor + count)
            cursor += count
            pendingByteCount += count
            if (pendingByteCount == pending.size) {
                frames.add(pending.copyOf())
                pendingByteCount = 0
            }
        }
        return frames
    }

    /** On stop/disconnect, discard the incomplete frame without inventing silence. */
    fun reset(): Int {
        val discarded = pendingByteCount
        pending.fill(0)
        pendingByteCount = 0
        return discarded
    }
}
