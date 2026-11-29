package glance.audio

import java.util.UUID

/** Serialized client state for speech_* only. Core still owns sessions, turns and cancellation. */
class SpeechInput(private val receiver: AudioReceiver) {
    enum class State { RECORDING, SUBMITTED }
    data class Snapshot(
        val sessionId: String?, val inputAttempt: AudioInputSession.Attempt?, val candidate: Boolean,
        val clientUtteranceId: String?, val state: State?, val turn: AudioReceiver.Turn?,
    )

    /** Consume immediately in order; these are requests, not acknowledgements of network delivery. */
    sealed interface Action {
        data object StopPlayback : Action
        data class SpeechStart(val clientUtteranceId: String) : Action
        data class SpeechMisfire(val clientUtteranceId: String) : Action
        /** Send pcm as one raw binary message, then speech_end with this ID and byteLength. */
        class SubmitSpeech internal constructor(val clientUtteranceId: String, val pcm: ByteArray) : Action {
            val byteLength: Int get() = pcm.size
            override fun toString() = "SubmitSpeech(clientUtteranceId=$clientUtteranceId, byteLength=$byteLength)"
        }
        data class PlaybackEnd(val turn: AudioReceiver.Turn) : Action
        data class PlaybackAbort(val turn: AudioReceiver.Turn, val outcome: String, val reason: String) : Action
    }

    private var sessionId: String? = null
    private var inputAttempt: AudioInputSession.Attempt? = null
    private var candidate = false
    private var utteranceId: String? = null
    private var state: State? = null
    private var turn: AudioReceiver.Turn? = null
    private var serverEnded = false
    val snapshot: Snapshot get() = Snapshot(sessionId, inputAttempt, candidate, utteranceId, state, turn)

    /** Apply validated session.created. The application must also stop the previous output driver. */
    fun connect(sessionId: String) {
        require(sessionId.length in 1..128) { "Invalid speech session ID" }
        if (this.sessionId == sessionId) return
        disconnect()
        this.sessionId = sessionId
        receiver.connect(sessionId)
    }

    /** Bind only a newly prepared attempt, after the old input has stopped and released resources. */
    fun startInput(attempt: AudioInputSession.Attempt): Boolean {
        if (sessionId == null || inputAttempt != null) return false
        inputAttempt = attempt
        candidate = false
        return true
    }

    /** Input stop/failure/retry invalidation never closes Core or a submitted answer. */
    fun stopInput(attempt: AudioInputSession.Attempt): List<Action> {
        if (inputAttempt !== attempt) return emptyList()
        inputAttempt = null
        candidate = false
        return discardSpeech()
    }

    /** Preserve processor order within an attempt; never relabel queued events with a new attempt. */
    fun accept(attempt: AudioInputSession.Attempt, event: AudioInputEvent): List<Action> {
        if (sessionId == null || inputAttempt !== attempt) return emptyList()
        when (event) {
            AudioInputEvent.CandidateStarted -> candidate = true
            AudioInputEvent.SpeechConfirmed -> {
                if (!candidate || state == State.RECORDING) return emptyList()
                clearTurn()
                val id = UUID.randomUUID().toString()
                utteranceId = id
                state = State.RECORDING
                return listOf(Action.StopPlayback, Action.SpeechStart(id))
            }
            is AudioInputEvent.UtteranceReady -> {
                if (!candidate || state != State.RECORDING) return emptyList()
                require(event.pcm.isNotEmpty() && event.pcm.size % 2 == 0 &&
                    event.pcm.size <= Pcm16.MAX_UTTERANCE_BYTES) { "Expected PCM16 mono, at most 15 seconds at 16 kHz" }
                val action = Action.SubmitSpeech(checkNotNull(utteranceId), event.pcm.copyOf())
                candidate = false
                state = State.SUBMITTED
                return listOf(action)
            }
            is AudioInputEvent.Discarded -> {
                candidate = false
                return discardSpeech()
            }
        }
        return emptyList()
    }

    /** CoreClient must filter connection/session/seq before calling these Core event methods. */
    fun turnStarted(turn: AudioReceiver.Turn, clientUtteranceId: String?): Boolean {
        if (turn.sessionId != sessionId) return false
        require(clientUtteranceId == null || clientUtteranceId.length in 1..128) { "Invalid utterance ID" }
        if (clientUtteranceId == null) {
            if (utteranceId != null) return false
        } else if (clientUtteranceId != utteranceId || this.turn != null) return false
        if (!receiver.activate(turn)) return false
        this.turn = turn
        serverEnded = false
        return true
    }

    /** EOF releases the question wait; audible completion still belongs to AudioReceiver. */
    fun turnEnded(turn: AudioReceiver.Turn, totalChunks: Long): List<Action> {
        if (this.turn != turn || serverEnded) return emptyList()
        serverEnded = true
        utteranceId = null
        state = null
        receiver.finish(turn, totalChunks)
        return observePlayback()
    }

    fun turnCancelled(turn: AudioReceiver.Turn): List<Action> =
        if (this.turn == turn) cancelResponse() else emptyList()

    /** Unscoped server errors are for the app to display; stale correlated errors are ignored. */
    fun turnFailed(turn: AudioReceiver.Turn? = null, clientUtteranceId: String? = null): List<Action> {
        if (turn == null && clientUtteranceId == null) return emptyList()
        if (turn != null && turn != this.turn) return emptyList()
        if (clientUtteranceId != null && clientUtteranceId != utteranceId) return emptyList()
        return cancelResponse()
    }

    /** A synchronous speechStart/submitSpeech send failed while the Core connection is still open. */
    fun speechSendFailed(clientUtteranceId: String): List<Action> {
        if (clientUtteranceId != utteranceId) return emptyList()
        candidate = false
        utteranceId = null
        state = null
        clearTurn()
        return listOf(Action.StopPlayback, Action.SpeechMisfire(clientUtteranceId))
    }

    /** Call after receive/finish/resume/driver callbacks. Never manufacture an ended callback. */
    fun observePlayback(): List<Action> {
        val ref = turn ?: return emptyList()
        val output = receiver.snapshot
        if (output.turn != ref) return emptyList()
        val actions: List<Action> = when (output.state) {
            AudioReceiver.State.COMPLETED -> listOf(Action.PlaybackEnd(ref))
            AudioReceiver.State.ERROR -> {
                val misfire = if (state == State.RECORDING) {
                    candidate = false
                    listOf(Action.SpeechMisfire(checkNotNull(utteranceId)))
                } else emptyList()
                utteranceId = null
                state = null
                listOf(Action.StopPlayback) + misfire + Action.PlaybackAbort(ref, "error", "playback_error")
            }
            else -> return emptyList()
        }
        turn = null // One terminal notification per accepted turn, with no automatic resend.
        return actions
    }

    /** Explicit user stop only; speech barge-in and Core cancellation must not call this method. */
    fun stopResponse(): List<Action> {
        val ref = turn
        val id = utteranceId
        val actions = mutableListOf<Action>()
        if (ref != null || id != null) actions.add(Action.StopPlayback)
        if (id != null) actions.add(Action.SpeechMisfire(id))
        if (ref != null) actions.add(Action.PlaybackAbort(ref, "stopped", "user_stop"))
        if (state == State.RECORDING) candidate = false
        utteranceId = null
        state = null
        clearTurn()
        return actions
    }

    /** Invalidate before app connection/capture/driver teardown; returns no send requests. */
    fun disconnect() {
        inputAttempt = null
        candidate = false
        utteranceId = null
        state = null
        turn = null
        serverEnded = false
        sessionId = null
        receiver.disconnect()
    }

    private fun discardSpeech(): List<Action> {
        if (state != State.RECORDING) return emptyList()
        val id = checkNotNull(utteranceId)
        utteranceId = null
        state = null
        clearTurn()
        return listOf(Action.StopPlayback, Action.SpeechMisfire(id))
    }

    private fun cancelResponse(): List<Action> {
        if (state == State.RECORDING) candidate = false
        utteranceId = null
        state = null
        clearTurn()
        return listOf(Action.StopPlayback)
    }

    private fun clearTurn() {
        turn?.let { receiver.cancel(it) }
        turn = null
        serverEnded = false
    }
}
