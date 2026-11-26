package glance.measure

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioTrack

/**
 * S4·S5의 고정 해설 재생. 출력 설정은 앱의 SmartphoneAdapter와 같다(USAGE_MEDIA).
 * pcm은 mono PCM16LE. 블로킹하므로 화면·SDK 콜백 스레드에서 부르지 않는다.
 */
class CommentaryPlayer(private val pcm: ByteArray, private val rate: Int) {
  @Volatile private var stopped = false

  /**
   * onState(true)는 재생 위치가 처음 움직였을 때, onState(false)는 끝났을 때 불린다.
   * 무선 전송 지연은 들어 있지 않아 실제 소리는 이보다 늦을 수 있다.
   * onRoute에는 출력 장치 종류와 이름이 온다. 재생 중 바뀌면 다시 불린다.
   */
  fun play(times: Int = 1, onState: (Boolean) -> Unit, onRoute: (String) -> Unit) {
    require(pcm.isNotEmpty() && pcm.size % 2 == 0 && times > 0) { "PCM16 mono가 필요하다" }
    val minimum = AudioTrack.getMinBufferSize(rate, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT)
    val track = AudioTrack.Builder()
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
      .setBufferSizeInBytes(maxOf(minimum, rate)) // 약 0.5초
      .setTransferMode(AudioTrack.MODE_STREAM)
      .build()
    var started = false
    var route = ""
    fun observe() {
      if (!started && track.playbackHeadPosition > 0) {
        started = true
        onState(true)
      }
      val device = track.routedDevice
      val current = if (device == null) "none" else "type=${device.type} name=${device.productName}"
      if (started && current != route) {
        route = current
        onRoute(current)
      }
    }
    try {
      check(track.state == AudioTrack.STATE_INITIALIZED) { "AudioTrack 초기화 실패" }
      track.play()
      var frames = 0L
      for (turn in 1..times) {
        var offset = 0
        while (!stopped && offset < pcm.size) {
          val size = track.write(pcm, offset, minOf(4096, pcm.size - offset))
          check(size > 0) { "AudioTrack write 오류: $size" }
          offset += size
          frames += size / 2
          observe()
        }
      }
      if (!stopped) {
        // 남은 버퍼가 나갈 때까지 기다린다. stop()은 재생 위치를 0으로 되돌려 완료를 알 수 없어 쓰지 않는다.
        val deadline = System.nanoTime() + 5_000_000_000L
        while (!stopped && track.playbackHeadPosition.toLong() < frames && System.nanoTime() < deadline) {
          observe()
          Thread.sleep(10)
        }
      }
    } finally {
      if (started) onState(false)
      try {
        track.pause()
        track.flush()
      } catch (_: IllegalStateException) {}
      track.release()
    }
  }

  fun stop() {
    stopped = true
  }
}
