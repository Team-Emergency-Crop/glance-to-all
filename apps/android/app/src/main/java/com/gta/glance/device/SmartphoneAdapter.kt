package com.gta.glance.device

import android.util.Log

/** 폰 마이크/스피커를 쓰는 어댑터. 지금은 껍데기이고, 다음 단계에서 채운다. */
class SmartphoneAdapter : DeviceAdapter {

  private val tag = "SmartphoneAdapter"

  override fun startMic(onFrame: (ByteArray) -> Unit) {
    Log.d(tag, "startMic (TODO: AudioRecord 16kHz mono PCM16)")
  }

  override fun stopMic() {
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
    Log.d(tag, "release")
  }
}
