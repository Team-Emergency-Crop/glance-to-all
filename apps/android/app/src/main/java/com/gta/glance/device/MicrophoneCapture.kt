package com.gta.glance.device

import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** Android 녹음기만 교체해 실제 스레드의 실패·종료 경합을 JVM에서 검증한다. */
internal interface PcmRecorder {
  fun start()
  /** 블로킹하지 않는다. 0은 아직 데이터 없음, 음수는 장치 오류다. */
  fun read(buffer: ByteArray): Int
  fun stop()
  fun release()
}

internal class MicrophoneCapture(
  private val createRecorder: () -> PcmRecorder,
  private val onCallbackError: (Exception) -> Unit,
) {
  private class Attempt(
    val id: Long,
    val listener: DeviceListener?,
    val onFrame: (ByteArray) -> Unit,
  ) {
    val stopRequested = CountDownLatch(1)
    val stopping: Boolean get() = stopRequested.count == 0L
  }

  private val lock = Any()
  private var current: Attempt? = null
  private var closed = false
  private var cleanupFailed = false

  fun start(id: Long, listener: DeviceListener?, onFrame: (ByteArray) -> Unit): Boolean {
    val attempt = synchronized(lock) {
      if (closed || cleanupFailed || current != null) return false
      Attempt(id, listener, onFrame).also { current = it }
    }
    try {
      Thread({ record(attempt) }, "microphone-$id").start()
    } catch (error: Exception) {
      finish(attempt, error, null)
    }
    return true
  }

  fun stop(id: Long) = synchronized(lock) {
    current?.takeIf { it.id == id }?.stopRequested?.countDown()
    Unit
  }

  fun release() = synchronized(lock) {
    closed = true
    current?.stopRequested?.countDown()
    Unit
  }

  private fun record(attempt: Attempt) {
    var recorder: PcmRecorder? = null
    var started = false
    var failure: Exception? = null
    var cleanupError: Exception? = null
    try {
      if (attempt.stopping) return
      recorder = createRecorder()
      if (attempt.stopping) return
      recorder.start()
      started = true
      if (attempt.stopping) return
      attempt.listener?.onMicStarted(attempt.id, PcmFormat(16000, 1, 16))
      val buffer = ByteArray(1024)
      while (!attempt.stopping) {
        val size = recorder.read(buffer)
        if (attempt.stopping) break
        check(size in 0..buffer.size) { "마이크 read 오류: $size" }
        if (size > 0) attempt.onFrame(buffer.copyOf(size))
        else attempt.stopRequested.await(10, TimeUnit.MILLISECONDS)
      }
    } catch (error: Exception) {
      if (!attempt.stopping) failure = error
    } finally {
      if (started) {
        try { recorder?.stop() } catch (error: Exception) { cleanupError = error }
      }
      try { recorder?.release() } catch (error: Exception) {
        if (cleanupError == null) cleanupError = error else cleanupError.addSuppressed(error)
      }
      finish(attempt, failure, cleanupError)
    }
  }

  private fun finish(attempt: Attempt, failure: Exception?, cleanupError: Exception?) {
    val error = failure ?: cleanupError
    if (error != null) notifySafely { attempt.listener?.onMicError(attempt.id, error) }
    synchronized(lock) {
      cleanupFailed = cleanupError != null
      current = null
    }
    notifySafely { attempt.listener?.onMicStopped(attempt.id, cleanupError) }
  }

  private inline fun notifySafely(callback: () -> Unit) {
    try { callback() } catch (error: Exception) { onCallbackError(error) }
  }
}
