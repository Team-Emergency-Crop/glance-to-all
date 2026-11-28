package glance.audio

import java.util.ArrayDeque

/** One queue per prepared attempt. Producers offer PCM; one worker runs until stop or failure. */
class AudioInputQueue(
    private val session: AudioInputSession,
    private val attempt: AudioInputSession.Attempt,
    val maxOutstandingFrames: Int = MAX_OUTSTANDING_FRAMES,
) {
    companion object {
        const val MAX_OUTSTANDING_FRAMES = 8
    }

    init { require(maxOutstandingFrames > 0) { "Audio input frame limit must be positive" } }

    class OverflowException(maxOutstandingFrames: Int = MAX_OUTSTANDING_FRAMES) :
        IllegalStateException("Audio input exceeded $maxOutstandingFrames outstanding frames")

    private val lock = Object()
    private val framer = Pcm16Framer()
    private val frames = ArrayDeque<ByteArray>()
    private var open = true
    private var started = false
    private var processing = false
    private var error: Exception? = null

    val isOpen: Boolean get() = synchronized(lock) { open }
    val failure: Exception? get() = synchronized(lock) { error }
    /** Includes the frame currently being inferred; excludes a final incomplete frame. */
    val outstandingFrames: Int get() = synchronized(lock) { frames.size + if (processing) 1 else 0 }

    /** Copies SDK-owned bytes before returning. A rejected chunk is never partially accepted. */
    fun offer(data: ByteArray, offset: Int = 0, length: Int = data.size - offset): Boolean =
        synchronized(lock) {
            if (!open) return false
            if (offset < 0 || length < 0 || offset > data.size || length > data.size - offset) {
                terminate(IllegalArgumentException("Invalid PCM slice"))
                return false
            }
            val additionalFrames = (framer.pendingByteCount.toLong() + length) / Pcm16.FRAME_BYTES
            if (additionalFrames + outstandingFrames > maxOutstandingFrames) {
                terminate(OverflowException(maxOutstandingFrames))
                return false
            }
            frames.addAll(framer.push(data, offset, length))
            lock.notifyAll()
            true
        }

    /** Immediate invalidation; run() must finish before the adapter releases VAD/capture resources. */
    fun stop() = synchronized(lock) { terminate(null) }

    /** Record a capture failure without mutating the session from the SDK callback thread. */
    fun fail(cause: Exception) = synchronized(lock) { terminate(cause) }

    /**
     * Blocking, single-use consumer. Call on an audio worker, never the UI or SDK callback thread.
     * Session lifecycle calls must wait for this method to return. Exceptions escape on this worker.
     * An event callback already entered at stop may finish; no new frames are taken after stop.
     */
    fun run(onEvent: (AudioInputEvent) -> Unit) {
        synchronized(lock) {
            check(!started) { "Audio input queue already started" }
            started = true
        }
        try {
            while (true) {
                val frame = synchronized(lock) {
                    while (open && frames.isEmpty()) lock.wait()
                    if (!open) return@synchronized null
                    processing = true
                    frames.removeFirst()
                } ?: break
                try {
                    if (isOpen) {
                        session.accept(attempt, frame) { event ->
                            if (isOpen) onEvent(event)
                        }
                    }
                } finally {
                    synchronized(lock) { processing = false }
                }
            }
        } catch (cause: Exception) {
            synchronized(lock) {
                // A consumer failure still matters if stop raced with the running inference.
                if (error == null) error = cause
                terminate(cause)
            }
            if (cause is InterruptedException) Thread.currentThread().interrupt()
        } finally {
            stop()
            val cause = failure
            if (cause != null) session.fail(attempt, cause) else session.stop(attempt)
        }
        failure?.let { throw it }
    }

    private fun terminate(cause: Exception?) {
        if (!open) return
        open = false
        error = cause
        frames.clear()
        framer.reset()
        lock.notifyAll()
    }
}
