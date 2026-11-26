package com.gta.glance.device

import android.annotation.SuppressLint
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.util.Log
import java.util.concurrent.Executors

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
  // write()가 버퍼가 찰 때까지 멈추므로, 화면(메인) 스레드가 막히지 않게 별도 스레드에서 쓴다.
  private val playExecutor = Executors.newSingleThreadExecutor()
  @Volatile private var playGeneration = 0 // stopPlayback 때마다 올려서, 대기 중인 재생을 버린다
  @Volatile private var track: AudioTrack? = null
  private var trackRate = 0

  /** 샘플레이트에 맞는 AudioTrack을 준비한다. 레이트가 바뀌면 새로 만든다. */
  private fun ensureTrack(rate: Int): AudioTrack? {
    track?.let {
      if (trackRate == rate) return it
      it.release()
      track = null
    }
    val minBuf = AudioTrack.getMinBufferSize(
      rate, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT
    )
    val t = AudioTrack.Builder()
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
    if (t.state != AudioTrack.STATE_INITIALIZED) {
      Log.e(tag, "AudioTrack 초기화 실패")
      listener?.onError("AudioTrack 초기화 실패")
      t.release()
      return null
    }
    track = t
    trackRate = rate
    return t
  }

  override fun playAudio(pcm: ByteArray, sampleRate: Int) {
    val gen = playGeneration
    Log.d(tag, "playAudio ${pcm.size} bytes @ $sampleRate Hz")
    playExecutor.execute {
      if (gen != playGeneration) return@execute // 그 사이 stopPlayback이 불렸음
      val t = ensureTrack(sampleRate) ?: return@execute
      t.play()
      var off = 0
      while (off < pcm.size && gen == playGeneration) {
        val n = t.write(pcm, off, minOf(4096, pcm.size - off))
        if (n < 0) {
          listener?.onError("AudioTrack write 오류: $n")
          break
        }
        off += n
      }
    }
  }

  override fun stopPlayback() {
    playGeneration++ // 대기 중인 재생과 쓰는 중인 반복문을 모두 중단시킴
    track?.let { runCatching { it.pause(); it.flush() } }
    Log.d(tag, "stopPlayback")
  }

  override fun showText(title: String, body: String) {
    // 폰은 앱 화면(SessionScreen)이 대신하므로 비워 둔다.
  }

  override fun release() {
    microphone.release()
    stopPlayback()
    track?.release()
    track = null
    playExecutor.shutdown()
    Log.d(tag, "release")
  }
}
