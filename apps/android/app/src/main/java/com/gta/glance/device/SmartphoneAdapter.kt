package com.gta.glance.device

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.util.Log

/** 폰 마이크/스피커를 쓰는 어댑터. 마이크 녹음은 구현됨, 재생(AudioTrack)은 다음 단계. */
class SmartphoneAdapter : DeviceAdapter {

  private val tag = "SmartphoneAdapter"

  // 폰은 항상 준비된 상태라서, 리스너가 붙으면 바로 onReady를 보낸다.
  override var listener: DeviceListener? = null
    set(value) {
      field = value
      value?.onReady()
    }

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

  override fun playAudio(pcm: ByteArray, sampleRate: Int) {
    Log.d(tag, "playAudio ${pcm.size} bytes @ $sampleRate Hz (TODO: AudioTrack)")
  }

  override fun stopPlayback() {
    Log.d(tag, "stopPlayback")
  }

  override fun showText(title: String, body: String) {
    // 폰은 앱 화면(SessionScreen)이 대신하므로 비워 둔다.
  }

  override fun release() {
    stopMic()
    Log.d(tag, "release")
  }
}
