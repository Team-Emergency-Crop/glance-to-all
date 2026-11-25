package glance.audio

/** Input lifecycle only. The adapter owns asynchronous capture/model acquisition and release. */
class AudioInputSession {
    enum class State { IDLE, STARTING, AWAITING_PCM, RUNNING, STOPPING, ERROR, BLOCKED }
    class Attempt internal constructor()

    var state = State.IDLE
        private set
    var failure: Exception? = null
        private set

    private var current: Attempt? = null
    private var framer: Pcm16Framer? = null
    private var processor: AudioInputProcessor? = null

    /** sourceReady comes from the adapter (glasses screen readiness for CXR-L). */
    fun start(sourceReady: Boolean): Attempt? {
        if (!sourceReady || (state != State.IDLE && state != State.ERROR)) return null
        val attempt = Attempt()
        current = attempt
        framer = Pcm16Framer()
        failure = null
        state = State.STARTING
        return attempt
    }

    /** Use a fresh VAD per attempt. If rejected, the adapter must release the late resource. */
    fun prepared(attempt: Attempt, vad: FrameVad): Boolean {
        if (current !== attempt || state != State.STARTING) return false
        processor = AudioInputProcessor(vad)
        state = State.AWAITING_PCM
        return true
    }

    /** Serialized callbacks only; copy SDK bytes before queuing them outside this method. */
    fun accept(
        attempt: Attempt,
        data: ByteArray,
        offset: Int = 0,
        length: Int = data.size - offset,
        onEvent: (AudioInputEvent) -> Unit,
    ) {
        if (!accepting(attempt)) return
        try {
            val frames = framer!!.push(data, offset, length)
            for (frame in frames) {
                if (!accepting(attempt)) break
                val events = processor!!.process(frame)
                state = State.RUNNING
                for (event in events) {
                    if (!accepting(attempt)) break
                    onEvent(event)
                }
            }
        } catch (error: Exception) {
            fail(attempt, error)
            throw error
        }
    }

    /** Invalidate input now; the returned attempt still needs adapter cleanup and stopped(). */
    fun stop(attempt: Attempt? = current): Attempt? {
        if (attempt == null || current !== attempt) return null
        if (state != State.STOPPING) {
            state = State.STOPPING
            framer?.reset()
            framer = null
            processor = null
        }
        return attempt
    }

    fun fail(attempt: Attempt, error: Exception): Boolean {
        if (current !== attempt || state == State.STOPPING) return false
        failure = error
        stop()
        return true
    }

    /** Acknowledge only after capture, pending acquisition and VAD release have all settled. */
    fun stopped(attempt: Attempt, cleanupError: Exception? = null): Boolean {
        if (current !== attempt || state != State.STOPPING) return false
        current = null
        state = when {
            cleanupError != null -> { failure = cleanupError; State.BLOCKED }
            failure != null -> State.ERROR
            else -> State.IDLE
        }
        return true
    }

    private fun accepting(attempt: Attempt) = current === attempt &&
        (state == State.AWAITING_PCM || state == State.RUNNING)
}
