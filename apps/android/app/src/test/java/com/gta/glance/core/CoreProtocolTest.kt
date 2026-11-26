package com.gta.glance.core

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Test

class CoreProtocolTest {
  private fun envelope(type: String, payload: String, seq: Long = 1, session: String = "s1") =
    """{"event_id":"e","seq":$seq,"session_id":"$session","type":"$type","ts":"t","payload":$payload}"""

  @Test fun sessionCreated() {
    val event = CoreProtocol.parseEvent("""{"type":"session.created","session_id":"s1","capabilities":{}}""")
    assertEquals(CoreEvent.SessionCreated("s1"), event)
  }

  @Test fun pong() {
    assertEquals(CoreEvent.Pong, CoreProtocol.parseEvent("""{"type":"pong"}"""))
  }

  @Test fun turnStartForUserSpeech() {
    val event = CoreProtocol.parseEvent(
      envelope("turn_start", """{"turn_id":"t1","client_utterance_id":"u1","artwork_id":"a1","trigger":"user_speech"}""")
    ) as CoreEvent.TurnStart
    assertEquals("t1", event.turnId)
    assertEquals("u1", event.clientUtteranceId)
    assertEquals("a1", event.artworkId)
  }

  @Test fun turnStartForAutoCommentaryHasNoUtteranceId() {
    val event = CoreProtocol.parseEvent(
      envelope("turn_start", """{"turn_id":"t1","client_utterance_id":null,"artwork_id":null}""")
    ) as CoreEvent.TurnStart
    assertNull(event.clientUtteranceId)
    assertNull(event.artworkId)
  }

  @Test fun turnStartRejectsEmptyUtteranceId() {
    assertThrows(IllegalArgumentException::class.java) {
      CoreProtocol.parseEvent(envelope("turn_start", """{"turn_id":"t1","client_utterance_id":""}"""))
    }
  }

  @Test fun transcriptAndTurnEnd() {
    val transcript = CoreProtocol.parseEvent(envelope("transcript", """{"turn_id":"t1","text":"안녕"}""", 2))
    assertEquals(CoreEvent.Transcript("s1", 2, "t1", "안녕"), transcript)
    val end = CoreProtocol.parseEvent(envelope("turn_end", """{"turn_id":"t1","total_chunks":3}""", 3))
    assertEquals(CoreEvent.TurnEnd("s1", 3, "t1", 3), end)
  }

  @Test fun turnCancelKeepsReason() {
    val event = CoreProtocol.parseEvent(envelope("turn_cancel", """{"turn_id":"t1","reason":"barge_in"}"""))
    assertEquals(CoreEvent.TurnCancel("s1", 1, "t1", "barge_in"), event)
  }

  @Test fun errorEvent() {
    val event = CoreProtocol.parseEvent(
      envelope("error", """{"code":"STT_FAILED","message":"실패","turn_id":"t1","stage":"stt"}""")
    ) as CoreEvent.Error
    assertEquals("STT_FAILED", event.code)
    assertEquals("t1", event.turnId)
    assertNull(event.clientUtteranceId)
  }

  @Test fun errorWithoutPayloadMeansUnsupportedCore() {
    assertThrows(IllegalArgumentException::class.java) {
      CoreProtocol.parseEvent("""{"type":"error","message":"unsupported"}""")
    }
  }

  @Test fun rejectsBadMessages() {
    val bad = listOf(
      "not json",
      """{"type":"unknown_event","session_id":"s1","seq":1,"payload":{}}""",
      """{"type":"turn_end","session_id":"s1","seq":-1,"payload":{"turn_id":"t","total_chunks":1}}""",
      """{"type":"turn_end","session_id":"s1","seq":"1","payload":{"turn_id":"t","total_chunks":1}}""",
      """{"type":"turn_end","session_id":"s1","seq":1,"payload":{"turn_id":"t","total_chunks":1.5}}""",
      """{"type":"turn_end","session_id":"","seq":1,"payload":{"turn_id":"t","total_chunks":1}}""",
      """{"type":"transcript","session_id":"s1","seq":1,"payload":{"turn_id":"t","text":1}}""",
    )
    for (text in bad) {
      assertThrows(text, IllegalArgumentException::class.java) { CoreProtocol.parseEvent(text) }
    }
  }

  @Test fun outgoingMessagesUseOnlyDocumentedFields() {
    assertEquals(setOf("type", "client_utterance_id"), keys(CoreProtocol.speechStart("u1")))
    assertEquals(setOf("type", "client_utterance_id", "byte_length"), keys(CoreProtocol.speechEnd("u1", 320)))
    assertEquals(setOf("type", "client_utterance_id"), keys(CoreProtocol.speechMisfire("u1")))
    assertEquals(setOf("type", "turn_id"), keys(CoreProtocol.playbackEnd("t1")))
    val abort = JSONObject(CoreProtocol.playbackAbort("t1", PlaybackOutcome.STOPPED, "user_stop"))
    assertEquals("stopped", abort.getString("outcome"))
    assertEquals(setOf("type", "turn_id", "outcome", "reason"), keys(abort.toString()))
    assertEquals(320, JSONObject(CoreProtocol.speechEnd("u1", 320)).getInt("byte_length"))
  }

  private fun keys(json: String): Set<String> = JSONObject(json).keys().asSequence().toSet()
}
