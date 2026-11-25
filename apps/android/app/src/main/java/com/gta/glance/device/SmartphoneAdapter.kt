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
  override var listener: DeviceListener? = null
    set(value) {
      field = value
      value?.onReady()
    }

  // ---- 마이크 ----
  private val sampleRate = 16000
  private val frameBytes = 1024 // 32ms 분량 (512샘플 * 2byte), VAD 프레임과 동일
  private var recorder: AudioRecord? = null
  private var recordThread: Thread? = null
  @Volatile private var recording = false

  @SuppressLint("MissingPermission") // 권한 요청은 화면(MainActivity)에서 처리
  override fun startMic(onFrame: (ByteArray) -> Unit) {
    if (recording) return
    val minBuf = AudioRecord.getMinBufferSize(
      sampleRate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
    )
    val rec = AudioRecord(
      MediaRecorder.AudioSource.MIC, sampleRate,
      AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
      maxOf(minBuf, frameBytes * 4)
    )
    if (rec.state != AudioRecord.STATE_INITIALIZED) {
      Log.e(tag, "AudioRecord 초기화 실패 (권한 확인)")
      listener?.onError("AudioRecord 초기화 실패 (권한 확인)")
      rec.release()
      return
    }
    recorder = rec
    recording = true
    rec.startRecording()
    recordThread = Thread {
      val buf = ByteArray(frameBytes)
      while (recording) {
        val n = rec.read(buf, 0, buf.size)
        if (n < 0) {
          listener?.onError("마이크 read 오류: $n")
          break
        }
        if (n > 0) onFrame(buf.copyOf(n))
      }
    }.also { it.start() }
    listener?.onMicStarted(PcmFormat(sampleRate, 1, 16))
    Log.d(tag, "startMic: 16kHz mono PCM16, ${frameBytes}B/frame")
  }

  override fun stopMic() {
    if (!recording) return
    recording = false
    recordThread?.join(500)
    recordThread = null
    recorder?.let {
      runCatching { it.stop() }
      it.release()
    }
    recorder = null
    listener?.onMicStopped()
    Log.d(tag, "stopMic")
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
    stopMic()
    stopPlayback()
    track?.release()
    track = null
    playExecutor.shutdown()
    Log.d(tag, "release")
  }
}
