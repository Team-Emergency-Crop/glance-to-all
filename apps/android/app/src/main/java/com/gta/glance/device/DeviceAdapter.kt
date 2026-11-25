package com.gta.glance.device

/**
 * 기기(폰/글라스)별로 달라지는 입출력을 한곳에 모은 규약.
 * 앱의 나머지(CoreClient, SessionManager, UI)는 이 인터페이스만 알면 된다.
 */
interface DeviceAdapter {

  /** 마이크 입력 시작. 16 kHz mono PCM16 프레임을 onFrame으로 전달한다. */
  fun startMic(onFrame: (ByteArray) -> Unit)

  /** 마이크 입력 중지. */
  fun stopMic()

  /** 스피커 출력. PCM16 청크를 재생 큐에 추가한다. */
  fun playAudio(pcm: ByteArray, sampleRate: Int)

  /** 재생 즉시 중단 (playback_abort). 큐도 비운다. */
  fun stopPlayback()

  /** 기기 화면에 텍스트 표시. 폰은 앱 화면이 대신하므로 비워 둬도 된다. */
  fun showText(title: String, body: String)

  /** 자원 정리. */
  fun release()
}
