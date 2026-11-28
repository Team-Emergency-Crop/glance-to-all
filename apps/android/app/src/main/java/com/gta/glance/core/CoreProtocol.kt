package com.gta.glance.core

import org.json.JSONException
import org.json.JSONObject

/** Core → 앱 JSON 이벤트. 오디오 binary는 여기서 다루지 않는다. */
sealed interface CoreEvent {
  /** 봉투 없는 flat JSON. */
  data class SessionCreated(val sessionId: String) : CoreEvent

  data object Pong : CoreEvent

  /** { event_id, seq, session_id, type, ts, payload } 봉투를 가진 이벤트. */
  sealed interface Enveloped : CoreEvent {
    val sessionId: String
    val seq: Long
  }

  data class TurnStart(
    override val sessionId: String,
    override val seq: Long,
    val turnId: String,
    /** 자동 해설이면 null. */
    val clientUtteranceId: String?,
    val artworkId: String?,
  ) : Enveloped

  data class Transcript(
    override val sessionId: String,
    override val seq: Long,
    val turnId: String,
    val text: String,
  ) : Enveloped

  data class TurnEnd(
    override val sessionId: String,
    override val seq: Long,
    val turnId: String,
    val totalChunks: Int,
  ) : Enveloped

  data class TurnCancel(
    override val sessionId: String,
    override val seq: Long,
    val turnId: String,
    val reason: String?,
  ) : Enveloped

  data class Error(
    override val sessionId: String,
    override val seq: Long,
    val turnId: String?,
    val clientUtteranceId: String?,
    val code: String,
    val message: String,
  ) : Enveloped
}

enum class PlaybackOutcome(val wire: String) { ERROR("error"), STOPPED("stopped") }

object CoreProtocol {
  const val MAX_EVENT_BYTES = 64 * 1024

  private fun bad(message: String): Nothing = throw IllegalArgumentException(message)

  private fun isId(value: String) = value.length in 1..128

  private fun JSONObject.requiredId(key: String): String =
    (opt(key) as? String)?.takeIf(::isId) ?: bad("Core 식별자가 올바르지 않습니다: $key")

  /** 없거나 null이면 null. 값이 있는데 올바른 id가 아니면 오류. */
  private fun JSONObject.optionalId(key: String): String? {
    val value = opt(key)
    if (JSONObject.NULL.equals(value)) return null
    return (value as? String)?.takeIf(::isId) ?: bad("Core 식별자가 올바르지 않습니다: $key")
  }

  private fun JSONObject.requiredLong(key: String): Long = when (val value = opt(key)) {
    is Int -> value.toLong()
    is Long -> value
    else -> bad("Core 숫자가 올바르지 않습니다: $key")
  }.also { if (it < 0) bad("Core 숫자가 올바르지 않습니다: $key") }

  /** Core가 보낸 JSON 텍스트 한 개를 해석한다. 형식이 틀리면 IllegalArgumentException. */
  fun parseEvent(text: String): CoreEvent {
    if (text.toByteArray(Charsets.UTF_8).size > MAX_EVENT_BYTES) bad("Core 메시지 크기가 올바르지 않습니다.")
    val root = try {
      JSONObject(text)
    } catch (cause: JSONException) {
      throw IllegalArgumentException("Core 메시지가 JSON이 아닙니다.", cause)
    }
    val type = root.opt("type") as? String ?: bad("Core 메시지에 type이 없습니다.")
    if (type == "session.created") return CoreEvent.SessionCreated(root.requiredId("session_id"))
    if (type == "pong") return CoreEvent.Pong
    if (type == "error" && root.opt("payload") == null) {
      bad("이 Core 서버는 음성 이벤트를 지원하지 않습니다. 버전을 확인하세요.")
    }

    val sessionId = root.requiredId("session_id")
    val seq = root.requiredLong("seq")
    val payload = root.opt("payload") as? JSONObject ?: bad("Core payload가 올바르지 않습니다.")
    return when (type) {
      "turn_start" -> CoreEvent.TurnStart(
        sessionId, seq,
        turnId = payload.requiredId("turn_id"),
        clientUtteranceId = payload.optionalId("client_utterance_id"),
        artworkId = payload.optionalId("artwork_id"),
      )
      "transcript" -> CoreEvent.Transcript(
        sessionId, seq,
        turnId = payload.requiredId("turn_id"),
        text = payload.opt("text") as? String ?: bad("Core 전사 결과가 올바르지 않습니다."),
      )
      "turn_end" -> CoreEvent.TurnEnd(
        sessionId, seq,
        turnId = payload.requiredId("turn_id"),
        totalChunks = payload.requiredLong("total_chunks").also {
          if (it > Int.MAX_VALUE) bad("Core 출력 개수가 올바르지 않습니다.")
        }.toInt(),
      )
      "turn_cancel" -> CoreEvent.TurnCancel(
        sessionId, seq,
        turnId = payload.requiredId("turn_id"),
        reason = payload.opt("reason") as? String,
      )
      "error" -> CoreEvent.Error(
        sessionId, seq,
        turnId = payload.optionalId("turn_id"),
        clientUtteranceId = payload.optionalId("client_utterance_id"),
        code = payload.opt("code") as? String ?: bad("Core 오류 형식이 올바르지 않습니다."),
        message = payload.opt("message") as? String ?: bad("Core 오류 형식이 올바르지 않습니다."),
      )
      else -> bad("지원하지 않는 Core 이벤트입니다: $type")
    }
  }

  // 앱 → Core. Core 모델은 추가 필드를 거절하므로 문서의 필드만 보낸다.

  fun speechStart(utteranceId: String): String =
    JSONObject().put("type", "speech_start").put("client_utterance_id", utteranceId).toString()

  fun speechEnd(utteranceId: String, byteLength: Int): String =
    JSONObject().put("type", "speech_end").put("client_utterance_id", utteranceId)
      .put("byte_length", byteLength).toString()

  fun speechMisfire(utteranceId: String): String =
    JSONObject().put("type", "speech_misfire").put("client_utterance_id", utteranceId).toString()

  fun playbackEnd(turnId: String): String =
    JSONObject().put("type", "playback_end").put("turn_id", turnId).toString()

  fun playbackAbort(turnId: String, outcome: PlaybackOutcome, reason: String): String =
    JSONObject().put("type", "playback_abort").put("turn_id", turnId)
      .put("outcome", outcome.wire).put("reason", reason).toString()
}
