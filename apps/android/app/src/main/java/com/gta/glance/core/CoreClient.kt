package com.gta.glance.core

import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString

enum class CoreClientState { IDLE, CONNECTING, READY, ERROR }

/**
 * 콜백은 OkHttp나 타이머 스레드에서 호출된다. UI는 메인 스레드로 넘기고, 오래 걸리는 작업은 하지 않는다.
 * 오디오 binary는 해석하지 않고 그대로 넘긴다(CoreAudioFrame.decode는 호출하는 쪽에서 쓴다).
 */
interface CoreClientListener {
  fun onState(state: CoreClientState, message: String, sessionId: String?)

  /** session.created 이후 같은 세션의 새 이벤트만 온다(seq가 이전 이하이면 걸러진다). */
  fun onEvent(event: CoreEvent.Enveloped)

  fun onAudioFrame(sessionId: String, frame: ByteArray)

  fun onError(message: String)
}

/** Core의 /ws/session에 연결하는 WebSocket 클라이언트. 세션과 턴은 Core가 발급한다. */
class CoreClient(
  private val listener: CoreClientListener,
  private val httpClient: OkHttpClient = defaultHttpClient(),
  private val sessionTimeoutMs: Long = SESSION_TIMEOUT_MS,
) {
  private val lock = Any()
  private val timer: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor { task ->
    Thread(task, "core-client-timer").apply { isDaemon = true }
  }
  private var socket: WebSocket? = null
  private var currentSessionId: String? = null
  private var lastSeq = -1L
  private var timeout: ScheduledFuture<*>? = null
  private var disposed = false

  /** session.created를 받은 열린 연결에서만 문자열이다. */
  val sessionId: String? get() = synchronized(lock) { if (socket != null) currentSessionId else null }
  val ready: Boolean get() = sessionId != null

  fun connect(url: String) {
    synchronized(lock) {
      if (disposed || socket != null) return
      val request = try {
        Request.Builder().url(url).build()
      } catch (cause: IllegalArgumentException) {
        val message = "Core 주소가 올바르지 않습니다: $url"
        listener.onState(CoreClientState.ERROR, message, null)
        listener.onError(message)
        return
      }
      lastSeq = -1L
      currentSessionId = null
      val ws = httpClient.newWebSocket(request, Callbacks())
      socket = ws
      listener.onState(CoreClientState.CONNECTING, "Core 세션을 연결하고 있습니다.", null)
      timeout = timer.schedule({ onTimeout(ws) }, sessionTimeoutMs, TimeUnit.MILLISECONDS)
    }
  }

  fun speechStart(utteranceId: String): Boolean = sendText(CoreProtocol.speechStart(utteranceId))

  fun speechMisfire(utteranceId: String): Boolean = sendText(CoreProtocol.speechMisfire(utteranceId))

  fun playbackEnd(turnId: String): Boolean = sendText(CoreProtocol.playbackEnd(turnId))

  fun playbackAbort(turnId: String, outcome: PlaybackOutcome, reason: String): Boolean =
    sendText(CoreProtocol.playbackAbort(turnId, outcome, reason))

  /** 16kHz mono PCM16LE 한 발화를 binary 한 메시지로 보낸 뒤 speech_end를 보낸다. */
  fun submitSpeech(utteranceId: String, pcm: ByteArray): Boolean = synchronized(lock) {
    val ws = readySocket()
    when {
      ws == null -> false
      pcm.isEmpty() || pcm.size % 2 != 0 || pcm.size > MAX_INPUT_BYTES -> {
        listener.onError("Core 입력은 16kHz mono PCM16이며 최대 15초입니다.")
        false
      }
      ws.queueSize() > MAX_INPUT_BYTES -> {
        listener.onError("Core 음성 전송이 밀렸습니다. 다시 연결하세요.")
        false
      }
      !ws.send(pcm.toByteString()) -> {
        fail("Core에 음성을 보내지 못했습니다.")
        false
      }
      else -> sendText(CoreProtocol.speechEnd(utteranceId, pcm.size))
    }
  }

  fun disconnect() {
    synchronized(lock) {
      if (!closeSocket(graceful = true)) return
      if (!disposed) listener.onState(CoreClientState.IDLE, "Core 연결을 종료했습니다.", null)
    }
  }

  fun dispose() {
    synchronized(lock) {
      disposed = true
      closeSocket(graceful = true)
    }
    timer.shutdownNow()
  }

  private fun readySocket(): WebSocket? = if (currentSessionId != null) socket else null

  private fun sendText(text: String): Boolean = synchronized(lock) {
    val ws = readySocket()
    when {
      ws == null -> false
      ws.send(text) -> true
      else -> {
        fail("Core에 메시지를 보내지 못했습니다.")
        false
      }
    }
  }

  private fun onTimeout(ws: WebSocket) {
    synchronized(lock) {
      if (disposed || ws !== socket || currentSessionId != null) return
      fail("Core 세션 응답 시간이 초과됐습니다.")
    }
  }

  private fun fail(message: String) {
    synchronized(lock) {
      if (!closeSocket(graceful = false)) return
      if (!disposed) {
        listener.onState(CoreClientState.ERROR, message, null)
        listener.onError(message)
      }
    }
  }

  /** 소켓이 있었으면 정리하고 true. */
  private fun closeSocket(graceful: Boolean): Boolean {
    val ws = socket ?: return false
    socket = null
    currentSessionId = null
    lastSeq = -1L
    timeout?.cancel(false)
    timeout = null
    if (graceful) ws.close(1000, null) else ws.cancel()
    return true
  }

  private fun handle(webSocket: WebSocket, block: () -> Unit) {
    synchronized(lock) {
      if (disposed || webSocket !== socket) return
      try {
        block()
      } catch (cause: IllegalArgumentException) {
        fail(cause.message ?: "Core 메시지를 처리하지 못했습니다.")
      }
    }
  }

  private fun receiveText(text: String) {
    when (val event = CoreProtocol.parseEvent(text)) {
      is CoreEvent.SessionCreated -> {
        val known = currentSessionId
        require(known == null || known == event.sessionId) { "Core 세션 식별자가 올바르지 않습니다." }
        timeout?.cancel(false)
        timeout = null
        currentSessionId = event.sessionId
        listener.onState(CoreClientState.READY, "Core 세션 연결 완료.", event.sessionId)
      }
      CoreEvent.Pong -> Unit
      is CoreEvent.Enveloped -> {
        if (event.sessionId != currentSessionId) return
        if (event.seq <= lastSeq) return
        lastSeq = event.seq
        listener.onEvent(event)
      }
    }
  }

  private fun receiveBinary(bytes: ByteString) {
    val session = currentSessionId ?: return
    require(bytes.size in 4..MAX_AUDIO_FRAME_BYTES) { "Core 음성 프레임 크기가 올바르지 않습니다." }
    listener.onAudioFrame(session, bytes.toByteArray())
  }

  private inner class Callbacks : WebSocketListener() {
    override fun onMessage(webSocket: WebSocket, text: String) = handle(webSocket) { receiveText(text) }

    override fun onMessage(webSocket: WebSocket, bytes: ByteString) = handle(webSocket) { receiveBinary(bytes) }

    override fun onClosing(webSocket: WebSocket, code: Int, reason: String) =
      handle(webSocket) { fail("Core 연결이 종료됐습니다. 입력을 정리한 뒤 다시 연결하세요.") }

    override fun onClosed(webSocket: WebSocket, code: Int, reason: String) =
      handle(webSocket) { fail("Core 연결이 종료됐습니다. 입력을 정리한 뒤 다시 연결하세요.") }

    override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) =
      handle(webSocket) { fail("Core 연결에 실패했습니다. 서버와 접속 주소를 확인하세요.") }
  }

  companion object {
    const val SESSION_TIMEOUT_MS = 15_000L

    /** 16kHz mono PCM16 15초. */
    const val MAX_INPUT_BYTES = 16_000 * 2 * 15
    const val MAX_AUDIO_FRAME_BYTES = 4 + 4096 + 10 * 1024 * 1024

    fun defaultHttpClient(): OkHttpClient = OkHttpClient.Builder()
      .readTimeout(0, TimeUnit.MILLISECONDS)
      .pingInterval(20, TimeUnit.SECONDS)
      .build()
  }
}
