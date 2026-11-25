package glance.audio

import java.io.ByteArrayOutputStream
import java.util.ArrayDeque

/** Buffers VAD-labelled frames; does not run VAD, send events, or own a Core turn. */
class UtteranceBuffer {
    enum class State { IDLE, CANDIDATE, CONFIRMED }
    data class LimitExceeded(val wasConfirmed: Boolean)

    var state: State = State.IDLE
        private set
    val byteCount: Int get() = audio.size()

    private val history = ArrayDeque<ByteArray>()
    private val audio = ByteArrayOutputStream()

    /** Call before appending the first candidate frame so pre-roll is not duplicated. */
    fun begin() {
        check(state == State.IDLE) { "Finish or cancel the previous candidate first" }
        for (frame in history) audio.write(frame, 0, frame.size)
        history.clear()
        state = State.CANDIDATE
    }

    /** True only once, when VAD has met its minimum speech condition. */
    fun confirm(): Boolean {
        if (state != State.CANDIDATE) return false
        state = State.CONFIRMED
        return true
    }

    /** On the cap, discard and return to IDLE. Caller must reset VAD and skip this frame's remaining events. */
    fun append(frame: ByteArray): LimitExceeded? {
        require(frame.size == Pcm16.FRAME_BYTES) { "Expected one 512-sample PCM16 frame" }
        when (state) {
            State.IDLE -> {
                if (history.size == Pcm16.PRE_SPEECH_FRAMES) history.removeFirst()
                history.addLast(frame.copyOf())
            }
            State.CANDIDATE, State.CONFIRMED -> {
                if (frame.size >= Pcm16.MAX_UTTERANCE_BYTES - audio.size()) {
                    val event = LimitExceeded(state == State.CONFIRMED)
                    cancel()
                    return event
                }
                audio.write(frame, 0, frame.size)
            }
        }
        return null
    }

    /** Only confirmed, nonempty, within-cap audio is submit-ready. Includes pre-roll and end silence. */
    fun finish(): ByteArray? {
        val result = if (state == State.CONFIRMED && audio.size() > 0) audio.toByteArray() else null
        cancel()
        return result
    }

    /** Misfire, capture stop, input failure or session invalidation: do not submit partial speech. */
    fun cancel() {
        history.clear()
        audio.reset()
        state = State.IDLE
    }
}
