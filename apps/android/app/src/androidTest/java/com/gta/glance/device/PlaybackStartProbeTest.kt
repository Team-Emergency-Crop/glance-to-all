package com.gta.glance.device

import android.media.AudioTrack
import android.os.SystemClock
import android.util.Log
import androidx.test.ext.junit.runners.AndroidJUnit4
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith

/**
 * 측정용 계측 테스트. 폰 어댑터와 같은 AudioTrack 설정에서 짧은 조각 하나만 썼을 때 재생이 시작되는지 기록한다.
 * Core의 첫 TTS 조각은 250ms다. 시작 기준을 낮춘 경우와 비교하며, 결과는 판정하지 않고 logcat에 남긴다.
 * 버퍼를 가득 채운 기준 행이 시작되지 않을 때만 측정 자체가 잘못된 것으로 보고 실패한다. 무음을 쓴다.
 */
@RunWith(AndroidJUnit4::class)
class PlaybackStartProbeTest {
  @Test fun shortChunkStart() {
    for (thresholdMs in listOf<Int?>(null, 20)) {
      for (chunkMs in listOf(100, 250, 450, null)) { // null = 버퍼 전체(기준 행)
        val row = measure(chunkMs, thresholdMs)
        Log.i(TAG, row.text)
        if (chunkMs == null) assertNotNull("buffer-full baseline did not start: ${row.text}", row.startedMs)
      }
    }
  }

  private class Row(val text: String, val startedMs: Long?)

  private fun measure(chunkMs: Int?, thresholdMs: Int?): Row {
    val track = createPhoneAudioTrack(RATE)
    try {
      assertEquals(AudioTrack.STATE_INITIALIZED, track.state)
      if (thresholdMs != null) {
        val applied = track.setStartThresholdInFrames(RATE * thresholdMs / 1000)
        assertTrue("start threshold not applied: $applied", applied > 0)
      }
      val frames = chunkMs?.let { RATE * it / 1000 } ?: track.bufferSizeInFrames
      track.play()
      val wroteAt = SystemClock.elapsedRealtime()
      val written = track.write(ByteArray(frames * 2), 0, frames * 2, AudioTrack.WRITE_NON_BLOCKING)
      assertEquals("chunk must fit the empty buffer", frames * 2, written)
      var startedMs: Long? = null
      var head = 0
      while (SystemClock.elapsedRealtime() - wroteAt < WAIT_MS) {
        head = track.playbackHeadPosition
        if (head > 0 && startedMs == null) startedMs = SystemClock.elapsedRealtime() - wroteAt
        if (head >= frames) break
        SystemClock.sleep(5)
      }
      val text = "chunk=${chunkMs?.let { "${it}ms" } ?: "buffer"} " +
        "threshold=${thresholdMs?.let { "${it}ms" } ?: "default"} " +
        "frames=$frames buffer_frames=${track.bufferSizeInFrames} " +
        "start_threshold_frames=${track.startThresholdInFrames} " +
        "started_ms=${startedMs ?: "none"} played_frames=$head/$frames wait_ms=$WAIT_MS"
      return Row(text, startedMs)
    } finally {
      runCatching { track.pause(); track.flush() }
      track.release()
    }
  }

  private companion object {
    const val TAG = "PlaybackStartProbe"
    const val RATE = 24000 // Core TTS 출력 레이트
    const val WAIT_MS = 1500L
  }
}
