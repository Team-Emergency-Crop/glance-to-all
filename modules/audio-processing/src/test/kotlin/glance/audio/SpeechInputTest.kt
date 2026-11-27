package glance.audio

import kotlin.test.*

class SpeechInputTest {
    private val receiver = AudioReceiver()
    private val speech = SpeechInput(receiver)
    private var attempt = AudioInputSession().start(true)!!
    private val pcm = byteArrayOf(12, 34, 56, 78)
    private fun turn(id: String = "question", session: String = "s1") = AudioReceiver.Turn(session, id)

    private fun ready() {
        speech.connect("s1")
        assertTrue(speech.startInput(attempt))
    }
    private fun start(): String {
        assertTrue(speech.accept(attempt, AudioInputEvent.CandidateStarted).isEmpty())
        val actions = speech.accept(attempt, AudioInputEvent.SpeechConfirmed)
        assertEquals(SpeechInput.Action.StopPlayback, actions[0])
        return assertIs<SpeechInput.Action.SpeechStart>(actions[1]).clientUtteranceId
    }
    private fun submit() = assertIs<SpeechInput.Action.SubmitSpeech>(
        speech.accept(attempt, AudioInputEvent.UtteranceReady(pcm)).single())
    private fun receive(ref: AudioReceiver.Turn = turn()): AudioReceiver.PlaybackChunk {
        val header = CoreAudioFrame.Header(ref.sessionId, ref.turnId, 0, "audio/wav", 24000, 2, 2 * 1000.0 / 24000)
        assertEquals(AudioReceiver.ReceiveResult.ACCEPTED, receiver.receive(CoreAudioFrame.Decoded(header, pcm)))
        return assertNotNull(receiver.takeNext())
    }

    @Test fun onlyConfirmedSpeechCreatesUuidAndCompletedPcmIsOneSubmission() {
        ready()
        assertTrue(speech.accept(attempt, AudioInputEvent.SpeechConfirmed).isEmpty())
        speech.accept(attempt, AudioInputEvent.CandidateStarted)
        assertNull(speech.snapshot.clientUtteranceId)
        assertTrue(speech.accept(attempt, AudioInputEvent.Discarded(AudioInputEvent.Reason.TOO_SHORT, false)).isEmpty())
        val id = start()
        assertEquals(id, java.util.UUID.fromString(id).toString())
        assertTrue(speech.accept(attempt, AudioInputEvent.SpeechConfirmed).isEmpty())
        val submitted = submit()
        assertEquals(id, submitted.clientUtteranceId)
        assertEquals(4, submitted.byteLength)
        pcm.fill(0)
        assertContentEquals(byteArrayOf(12, 34, 56, 78), submitted.pcm)
        assertEquals("SubmitSpeech(clientUtteranceId=$id, byteLength=4)", submitted.toString())
        assertTrue(speech.accept(attempt, AudioInputEvent.UtteranceReady(pcm)).isEmpty())
        assertEquals(SpeechInput.State.SUBMITTED, speech.snapshot.state)
    }

    @Test fun capClosesOnlyUnsubmittedIdOnceAndDetectionContinues() {
        ready()
        val id = start()
        val actions = speech.accept(attempt, AudioInputEvent.Discarded(AudioInputEvent.Reason.LIMIT, true))
        assertEquals(listOf(SpeechInput.Action.StopPlayback, SpeechInput.Action.SpeechMisfire(id)), actions)
        assertTrue(speech.accept(attempt, AudioInputEvent.Discarded(AudioInputEvent.Reason.LIMIT, true)).isEmpty())
        assertFalse(speech.turnStarted(turn("late"), id))
        assertNotEquals(id, start())
        assertEquals(SpeechInput.State.RECORDING, speech.snapshot.state)
    }

    @Test fun inputStopClosesRecordingButPreservesSubmittedAnswerThroughRetry() {
        ready()
        val id = start()
        speech.turnStarted(turn(), id)
        submit()
        val chunk = receive()
        assertTrue(speech.stopInput(attempt).isEmpty())
        assertEquals(AudioReceiver.State.RECEIVING, receiver.snapshot.state)
        assertTrue(speech.turnEnded(turn(), 1).isEmpty())
        receiver.playbackEnded(chunk)
        assertEquals(listOf(SpeechInput.Action.PlaybackEnd(turn())), speech.observePlayback())
        val old = attempt
        attempt = AudioInputSession().start(true)!!
        assertTrue(speech.startInput(attempt))
        assertTrue(speech.accept(old, AudioInputEvent.CandidateStarted).isEmpty())
        assertTrue(speech.accept(old, AudioInputEvent.SpeechConfirmed).isEmpty())
        assertTrue(speech.stopInput(old).isEmpty())
        val next = start()
        assertEquals(listOf(SpeechInput.Action.StopPlayback, SpeechInput.Action.SpeechMisfire(next)), speech.stopInput(attempt))
        assertTrue(speech.stopInput(attempt).isEmpty())
    }

    @Test fun autoTurnAndStaleCoreEventsCannotReplacePendingQuestion() {
        ready()
        val id = start()
        assertFalse(speech.turnStarted(turn("other"), "wrong"))
        assertFalse(speech.turnStarted(turn("auto"), null))
        assertFalse(speech.turnStarted(turn(session = "old"), id))
        assertTrue(speech.turnStarted(turn(), id)) // Core may acknowledge before PCM submission.
        assertFalse(speech.turnStarted(turn(), id))
        submit()
        assertFalse(speech.turnStarted(turn("auto"), null))
        assertTrue(speech.turnEnded(turn("old"), 0).isEmpty())
        assertTrue(speech.turnCancelled(turn("old")).isEmpty())
        assertTrue(speech.turnFailed(turn(), "old-utterance").isEmpty())
        assertEquals(turn(), receiver.snapshot.turn)
        assertEquals(listOf(SpeechInput.Action.PlaybackEnd(turn())), speech.turnEnded(turn(), 0))
        assertTrue(speech.turnStarted(turn("auto"), null))
        assertFalse(speech.turnStarted(turn("late-question"), id))
    }

    @Test fun shortCandidateKeepsNarrationButConfirmationInvalidatesOldOutputImmediately() {
        ready()
        val auto = turn("auto")
        assertTrue(speech.turnStarted(auto, null))
        val chunk = receive(auto)
        speech.accept(attempt, AudioInputEvent.CandidateStarted)
        speech.accept(attempt, AudioInputEvent.Discarded(AudioInputEvent.Reason.TOO_SHORT, false))
        assertEquals(AudioReceiver.State.RECEIVING, receiver.snapshot.state)
        val id = start()
        assertEquals(AudioReceiver.State.CANCELLED, receiver.snapshot.state)
        assertNull(receiver.playbackEnded(chunk))
        assertTrue(speech.observePlayback().isEmpty())
        assertTrue(speech.turnCancelled(auto).isEmpty())
        assertTrue(speech.turnFailed(auto).isEmpty())
        assertTrue(speech.turnStarted(turn(), id))
    }

    @Test fun completionWaitsForEofAndAudibleEndAndPauseAndNotifiesOnlyOnce() {
        for (eofFirst in listOf(true, false)) {
            ready()
            val ref = turn(if (eofFirst) "eof-first" else "ended-first")
            assertTrue(speech.turnStarted(ref, null))
            val chunk = receive(ref)
            receiver.pause(ref)
            if (eofFirst) assertTrue(speech.turnEnded(ref, 1).isEmpty())
            receiver.playbackEnded(chunk)
            assertTrue(speech.observePlayback().isEmpty())
            if (!eofFirst) assertTrue(speech.turnEnded(ref, 1).isEmpty())
            receiver.resume(ref)
            assertEquals(listOf(SpeechInput.Action.PlaybackEnd(ref)), speech.observePlayback())
            assertTrue(speech.observePlayback().isEmpty())
            assertTrue(speech.turnEnded(ref, 1).isEmpty())
            assertTrue(speech.stopResponse().isEmpty())
            speech.disconnect()
        }
    }

    @Test fun playbackErrorAndExplicitStopNotifyOnceButCoreCancelDoesNot() {
        for (reason in listOf("playback", "count", "stop", "core")) {
            ready()
            val ref = turn(reason)
            speech.turnStarted(ref, null)
            val chunk = receive(ref)
            val actions = when (reason) {
                "playback" -> { receiver.playbackFailed(chunk); speech.observePlayback() }
                "count" -> speech.turnEnded(ref, 2)
                "stop" -> speech.stopResponse()
                else -> speech.turnCancelled(ref)
            }
            if (reason == "core") assertEquals(listOf(SpeechInput.Action.StopPlayback), actions)
            else assertEquals(listOf(SpeechInput.Action.StopPlayback,
                SpeechInput.Action.PlaybackAbort(ref, if (reason == "stop") "stopped" else "error",
                    if (reason == "stop") "user_stop" else "playback_error")), actions)
            assertTrue(speech.observePlayback().isEmpty())
            assertTrue(speech.stopResponse().isEmpty())
            assertTrue(speech.turnEnded(ref, 1).isEmpty())
            assertNull(receiver.playbackEnded(chunk))
            speech.disconnect()
        }
    }

    @Test fun turnErrorBeforeAcknowledgementClearsOnlyMatchingQuestion() {
        ready()
        val id = start()
        submit()
        assertTrue(speech.turnFailed(clientUtteranceId = "old").isEmpty())
        assertEquals(listOf(SpeechInput.Action.StopPlayback), speech.turnFailed(clientUtteranceId = id))
        assertTrue(speech.turnStarted(turn("auto"), null))
        assertTrue(speech.turnFailed(turn("old")).isEmpty())
    }

    @Test fun invalidPcmRetainsOpenIdUntilCallerStopsInputAndNeverSubmits() {
        ready()
        val id = start()
        for (invalid in listOf(byteArrayOf(), byteArrayOf(1), ByteArray(Pcm16.MAX_UTTERANCE_BYTES + 2))) {
            assertFailsWith<IllegalArgumentException> { speech.accept(attempt, AudioInputEvent.UtteranceReady(invalid)) }
        }
        assertEquals(listOf(SpeechInput.Action.StopPlayback, SpeechInput.Action.SpeechMisfire(id)), speech.stopInput(attempt))
    }

    @Test fun disconnectInvalidatesInputOutputAndLateEventsWithoutSending() {
        ready()
        val id = start()
        speech.turnStarted(turn(), id)
        val chunk = receive()
        speech.disconnect()
        assertNull(receiver.playbackEnded(chunk))
        assertTrue(speech.stopInput(attempt).isEmpty())
        assertTrue(speech.accept(attempt, AudioInputEvent.UtteranceReady(pcm)).isEmpty())
        assertFalse(speech.turnStarted(turn(), id))
        speech.connect("s2")
        assertFalse(speech.turnStarted(turn(), id))
        assertTrue(speech.observePlayback().isEmpty())
    }

    @Test fun sendFailureClosesMatchingIdOnceAndAllowsNextQuestion() {
        ready()
        val id = start()
        submit()
        assertTrue(speech.speechSendFailed("old").isEmpty())
        assertEquals(listOf(SpeechInput.Action.StopPlayback, SpeechInput.Action.SpeechMisfire(id)), speech.speechSendFailed(id))
        assertTrue(speech.speechSendFailed(id).isEmpty())
        assertFalse(speech.turnStarted(turn("late"), id))
        assertNotEquals(id, start())
    }

    @Test fun receiverFailureBeforeSubmissionClosesRecordingAndReleasesAutoTurnGate() {
        ready()
        val id = start()
        speech.turnStarted(turn(), id)
        receiver.fail(turn())
        assertEquals(listOf(SpeechInput.Action.StopPlayback, SpeechInput.Action.SpeechMisfire(id),
            SpeechInput.Action.PlaybackAbort(turn(), "error", "playback_error")), speech.observePlayback())
        assertTrue(speech.observePlayback().isEmpty())
        assertTrue(speech.turnStarted(turn("auto-next"), null))
        assertTrue(speech.accept(attempt, AudioInputEvent.UtteranceReady(pcm)).isEmpty())
    }

    @Test fun realInputSessionHandlesVariableChunksCapAndImmediateNextCandidate() {
        val input = AudioInputSession()
        attempt = input.start(true)!!
        var first = true
        input.prepared(attempt, object : FrameVad {
            override fun process(samples: FloatArray) = if (first) {
                first = false
                VadDecision(startsSpeech = true, confirmsSpeech = true)
            } else VadDecision()
            override fun reset() { first = true }
        })
        ready()
        val actions = mutableListOf<SpeechInput.Action>()
        val bytes = ByteArray(470 * Pcm16.FRAME_BYTES)
        var offset = 0
        while (offset < bytes.size) {
            val length = minOf(317, bytes.size - offset)
            input.accept(attempt, bytes, offset, length) { actions.addAll(speech.accept(attempt, it)) }
            offset += length
        }
        val starts = actions.filterIsInstance<SpeechInput.Action.SpeechStart>()
        assertEquals(2, starts.size)
        assertNotEquals(starts[0].clientUtteranceId, starts[1].clientUtteranceId)
        assertEquals(listOf(SpeechInput.Action.SpeechMisfire(starts[0].clientUtteranceId)),
            actions.filterIsInstance<SpeechInput.Action.SpeechMisfire>())
        assertTrue(actions.none { it is SpeechInput.Action.SubmitSpeech })
        assertEquals(AudioInputSession.State.RUNNING, input.state)
    }
}
