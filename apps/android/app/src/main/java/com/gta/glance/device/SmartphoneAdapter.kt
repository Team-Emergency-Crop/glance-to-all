package com.gta.glance.device

import android.annotation.SuppressLint
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.util.Log

/** 폰 마이크/스피커를 쓰는 어댑터. 마이크 녹음과 스피커 재생(AudioTrack) 구현됨. */
class SmartphoneAdapter : DeviceAdapter {

  private val tag = "SmartphoneAdapter"

  // 폰은 항상 준비된 상태라서, 리스너가 붙으면 바로 onReady를 보낸다.
  @Volatile override var listener: DeviceListener? = null
    set(value) {
      field = value
      value?.onReady()
    }

  // ---- 마이크 ----
  private val sampleRate = 16000
  private val frameBytes = 1024 // 32ms 분량 (512샘플 * 2byte), VAD 프레임과 동일
  private val microphone = MicrophoneCapture(
    createRecorder = ::createRecorder,
    onCallbackError = { Log.e(tag, "마이크 이벤트 콜백 실패", it) },
  )

  override fun startMic(attemptId: Long, onFrame: (ByteArray) -> Unit): Boolean =
    microphone.start(attemptId, listener, onFrame)

  override fun stopMic(attemptId: Long) = microphone.stop(attemptId)

  @SuppressLint("MissingPermission") // 세션 화면에서 요청하며, 철회·시작 실패도 onMicError/onMicStopped로 전달한다.
  private fun createRecorder(): PcmRecorder {
    val minBuf = AudioRecord.getMinBufferSize(
      sampleRate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
    )
    check(minBuf > 0) { "16kHz mono PCM16 마이크 버퍼 조회 실패: $minBuf" }
    val rec = AudioRecord(
      MediaRecorder.AudioSource.MIC, sampleRate,
      AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
      maxOf(minBuf, frameBytes * 4)
    )
    return object : PcmRecorder {
      override fun start() {
        check(rec.state == AudioRecord.STATE_INITIALIZED) { "AudioRecord 초기화 실패 (권한 확인)" }
        rec.startRecording()
        check(rec.recordingState == AudioRecord.RECORDSTATE_RECORDING) { "AudioRecord 녹음 시작 실패" }
      }
      override fun read(buffer: ByteArray): Int =
        rec.read(buffer, 0, buffer.size, AudioRecord.READ_NON_BLOCKING)
      override fun stop() = rec.stop()
      override fun release() = rec.release()
    }
  }

  // ---- 스피커 ----
  // 생성·쓰기·정리는 같은 작업 스레드에서 실행한다.
  private val playback = AudioPlayback(
    createOutput = ::createOutput,
    onError = { error ->
      Log.e(tag, "Playback failed", error)
      listener?.onError("음성 재생에 실패했습니다. 재생 장치와 연결 상태를 확인해 주세요.")
    },
    onCallbackError = { Log.e(tag, "Playback callback failed", it) },
  )

  private fun createOutput(rate: Int): PcmOutput {
    val t = createPhoneAudioTrack(rate)
    return object : PcmOutput {
      override fun play() {
        check(t.state == AudioTrack.STATE_INITIALIZED) { "AudioTrack initialization failed" }
        t.play()
      }
      override fun write(pcm: ByteArray, offset: Int, size: Int): Int =
        t.write(pcm, offset, size, AudioTrack.WRITE_NON_BLOCKING)
      override fun pause() = t.pause()
      override fun flush() = t.flush()
      override fun release() = t.release()
    }
  }

  override fun playAudio(pcm: ByteArray, sampleRate: Int) = playback.play(pcm, sampleRate)

  override fun stopPlayback() = playback.stop()

  override fun showText(title: String, body: String) {
    // 폰은 앱 화면(SessionScreen)이 대신하므로 비워 둔다.
  }

  override fun release() {
    microphone.release()
    playback.release()
    Log.d(tag, "release")
  }
}

/** 폰 재생용 AudioTrack. 계측 측정(PlaybackStartProbeTest)도 같은 설정을 쓰도록 분리했다. */
internal fun createPhoneAudioTrack(rate: Int): AudioTrack {
  val minBuf = AudioTrack.getMinBufferSize(
    rate, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT
  )
  check(minBuf > 0) { "AudioTrack buffer query failed: $minBuf" }
  return AudioTrack.Builder()
    .setAudioAttributes(
      AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_MEDIA)
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
        .build()
    )
    .setAudioFormat(
      AudioFormat.Builder()
        .setSampleRate(rate)
        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
        .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
        .build()
    )
    .setBufferSizeInBytes(maxOf(minBuf, rate)) // 약 0.5초 분량
    .setTransferMode(AudioTrack.MODE_STREAM)
    .build()
}
