package glance.audio

/** Synchronous decisions for the current frame, not delayed boundaries or callbacks. */
interface FrameVad {
    fun process(samples: FloatArray): VadDecision
    /** Clear both model memory and speech-boundary state before the next frame. */
    fun reset()
}

data class VadDecision(
    val startsSpeech: Boolean = false,
    val confirmsSpeech: Boolean = false,
    val endsSpeech: Boolean = false,
)

sealed interface AudioInputEvent {
    data object CandidateStarted : AudioInputEvent
    data object SpeechConfirmed : AudioInputEvent
    data class UtteranceReady(val pcm: ByteArray) : AudioInputEvent {
        override fun toString() = "UtteranceReady(byteLength=${pcm.size})"
    }
    data class Discarded(val reason: Reason, val wasConfirmed: Boolean) : AudioInputEvent
    enum class Reason { TOO_SHORT, LIMIT }
}

/** One serialized caller; consume each frame's events before supplying the next frame. */
class AudioInputProcessor(private val vad: FrameVad) {
    private val buffer = UtteranceBuffer()
    private var failed = false

    fun process(frame: ByteArray): List<AudioInputEvent> {
        check(!failed) { "Input processing failed; replace this processor and its VAD before reuse" }
        require(frame.size == Pcm16.FRAME_BYTES) { "Expected one 512-sample PCM16 frame" }
        try {
            val decision = vadNativeCall { vad.process(Pcm16.toFloatSamples(frame)) }
            val events = mutableListOf<AudioInputEvent>()
            if (decision.startsSpeech) {
                buffer.begin()
                events.add(AudioInputEvent.CandidateStarted)
            }
            val overflow = buffer.append(frame)
            if (overflow != null) {
                // Inference has returned: reset before another frame can reach the model.
                vadNativeCall { vad.reset() }
                return listOf(AudioInputEvent.Discarded(AudioInputEvent.Reason.LIMIT, overflow.wasConfirmed))
            }
            if (decision.confirmsSpeech && buffer.confirm()) {
                events.add(AudioInputEvent.SpeechConfirmed)
            }
            if (decision.endsSpeech && buffer.state != UtteranceBuffer.State.IDLE) {
                val wasConfirmed = buffer.state == UtteranceBuffer.State.CONFIRMED
                val pcm = buffer.finish()
                events.add(if (pcm != null) AudioInputEvent.UtteranceReady(pcm)
                    else AudioInputEvent.Discarded(AudioInputEvent.Reason.TOO_SHORT, wasConfirmed))
            }
            return events
        } catch (error: Exception) {
            buffer.cancel()
            failed = true
            throw error
        }
    }
}
