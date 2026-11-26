package glance.audio

import java.util.ArrayDeque
import kotlin.math.abs

/** Serialized state only. The application owns Core control events and the actual audio driver. */
class AudioReceiver {
    companion object {
        const val MAX_ITEMS = 256
        const val MAX_PCM_BYTES = 32 * 1024 * 1024
    }

    data class Turn(val sessionId: String, val turnId: String) {
        init { require(sessionId.length in 1..128 && turnId.length in 1..128) { "Invalid audio turn IDs" } }
    }
    enum class State { IDLE, RECEIVING, DRAINING, COMPLETED, CANCELLED, ERROR }
    enum class Failure { OUT_OF_ORDER, INVALID_AUDIO, CAPACITY, TOTAL_CHUNKS, PLAYBACK, PLAYBACK_ORDER }
    enum class ReceiveResult { ACCEPTED, NO_TURN, STALE_TURN, CLOSED_TURN, DUPLICATE, OUT_OF_ORDER, INVALID_AUDIO, CAPACITY }
    data class Outcome(val turn: Turn, val state: State, val failure: Failure? = null)
    data class Snapshot(
        val sessionId: String?, val turn: Turn?, val state: State, val paused: Boolean,
        val receivedCount: Long, val completedCount: Long, val totalChunks: Long?,
        val queuedCount: Int, val inFlightCount: Int, val heldBytes: Long, val failure: Failure?,
    )

    /** Also serves as an identity token for driver callbacks. Do not mutate or log its PCM. */
    class PlaybackChunk internal constructor(val header: CoreAudioFrame.Header, val pcm: ByteArray)

    private var sessionId: String? = null
    private var turn: Turn? = null
    private var state = State.IDLE
    private var paused = false
    private var receivedCount = 0L
    private var completedCount = 0L
    private var totalChunks: Long? = null
    private var heldBytes = 0L
    private var failure: Failure? = null
    private val queued = ArrayDeque<PlaybackChunk>()
    private val inFlight = ArrayDeque<PlaybackChunk>()

    val snapshot: Snapshot get() = Snapshot(sessionId, turn, state, paused, receivedCount,
        completedCount, totalChunks, queued.size, inFlight.size, heldBytes, failure)

    /** Apply a validated session.created; audio itself never establishes a session or turn. */
    fun connect(sessionId: String) {
        require(sessionId.length in 1..128) { "Invalid audio session ID" }
        if (this.sessionId == sessionId) return
        disconnect()
        this.sessionId = sessionId
    }

    /** Only the integration layer may activate the latest accepted Core turn_start. */
    fun activate(turn: Turn): Boolean {
        if (turn.sessionId != sessionId || turn == this.turn) return false
        clearAudio()
        this.turn = turn
        receivedCount = 0
        completedCount = 0
        totalChunks = null
        failure = null
        state = State.RECEIVING
        return true
    }

    /** Accept decoded output only. Copy before returning so producer-owned arrays may be reused. */
    fun receive(audio: CoreAudioFrame.Decoded): ReceiveResult {
        val ref = turn ?: return ReceiveResult.NO_TURN
        val header = audio.header
        if (header.sessionId != ref.sessionId || header.turnId != ref.turnId) return ReceiveResult.STALE_TURN
        if (state != State.RECEIVING) return ReceiveResult.CLOSED_TURN
        if (header.chunkSeq !in 0..9007199254740991L || header.chunkSeq > receivedCount) {
            terminate(State.ERROR, Failure.OUT_OF_ORDER)
            return ReceiveResult.OUT_OF_ORDER
        }
        if (header.chunkSeq < receivedCount) return ReceiveResult.DUPLICATE
        if (!validAudio(audio)) {
            terminate(State.ERROR, Failure.INVALID_AUDIO)
            return ReceiveResult.INVALID_AUDIO
        }
        if (queued.size + inFlight.size >= MAX_ITEMS || heldBytes + audio.pcm.size > MAX_PCM_BYTES) {
            terminate(State.ERROR, Failure.CAPACITY)
            return ReceiveResult.CAPACITY
        }
        queued.addLast(PlaybackChunk(header, audio.pcm.copyOf()))
        heldBytes += audio.pcm.size
        receivedCount++
        return ReceiveResult.ACCEPTED
    }

    /** May be called repeatedly to schedule continuous output; handed-off PCM still counts as held. */
    fun takeNext(): PlaybackChunk? {
        if (!active() || paused || queued.isEmpty()) return null
        return queued.removeFirst().also { inFlight.addLast(it) }
    }

    /** turn_end is server EOF, not audible completion. Null means waiting, duplicate, or stale. */
    fun finish(turn: Turn, totalChunks: Long): Outcome? {
        if (!current(turn)) return null
        if (totalChunks < 0 || totalChunks != receivedCount) return terminate(State.ERROR, Failure.TOTAL_CHUNKS)
        this.totalChunks = totalChunks
        state = State.DRAINING
        return checkCompletion()
    }

    /** Call only on normal audible end, in playback order; a successful write is not an end. */
    fun playbackEnded(chunk: PlaybackChunk): Outcome? {
        if (!active() || !inFlight.contains(chunk)) return null
        if (inFlight.peekFirst() !== chunk) return terminate(State.ERROR, Failure.PLAYBACK_ORDER)
        inFlight.removeFirst()
        heldBytes -= chunk.pcm.size
        completedCount++
        return checkCompletion()
    }

    fun playbackFailed(chunk: PlaybackChunk): Outcome? =
        if (active() && inFlight.contains(chunk)) terminate(State.ERROR, Failure.PLAYBACK) else null

    /** Gates handoff/completion and retains PCM; the caller must also pause its audio driver. */
    fun pause(turn: Turn): Boolean {
        if (!current(turn) || paused) return false
        paused = true
        return true
    }

    /** Resume the existing driver position, not a new copy of the in-flight chunk. */
    fun resume(turn: Turn): Outcome? {
        if (!current(turn) || !paused) return null
        paused = false
        return checkCompletion()
    }

    /** Invalidates callbacks before the caller stops/flushes its driver. */
    fun cancel(turn: Turn): Outcome? = if (current(turn)) terminate(State.CANCELLED) else null

    /** For decode/driver errors not associated with a handed-off chunk. */
    fun fail(turn: Turn): Outcome? = if (current(turn)) terminate(State.ERROR, Failure.PLAYBACK) else null

    /** Caller stops the driver as well. A reconnect must use Core's newly issued session ID. */
    fun disconnect() {
        clearAudio()
        sessionId = null
        turn = null
        state = State.IDLE
        receivedCount = 0
        completedCount = 0
        totalChunks = null
        failure = null
    }

    private fun active() = state == State.RECEIVING || state == State.DRAINING
    private fun current(turn: Turn) = this.turn == turn && active()

    private fun checkCompletion(): Outcome? =
        if (state == State.DRAINING && !paused && completedCount == totalChunks &&
            queued.isEmpty() && inFlight.isEmpty()) terminate(State.COMPLETED) else null

    private fun terminate(state: State, failure: Failure? = null): Outcome {
        clearAudio()
        this.state = state
        this.failure = failure
        return Outcome(checkNotNull(turn), state, failure)
    }

    private fun clearAudio() {
        queued.clear()
        inFlight.clear()
        heldBytes = 0
        paused = false
    }

    private fun validAudio(audio: CoreAudioFrame.Decoded): Boolean {
        val header = audio.header
        return audio.pcm.size in 2..(CoreAudioFrame.MAX_WAV_BYTES - 44) && audio.pcm.size % 2 == 0 &&
            header.sampleCount == audio.pcm.size / 2L && header.sampleRateHz in 8000..96000 &&
            header.mimeType == "audio/wav" && header.durationMs.isFinite() &&
            abs(header.durationMs - header.sampleCount * 1000.0 / header.sampleRateHz) <= 0.01
    }
}
