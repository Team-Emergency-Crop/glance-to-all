package com.gta.glance.device

/** PCM 오디오 형식. 바이트 순서는 항상 little-endian. */
data class PcmFormat(val sampleRate: Int, val channels: Int, val bitsPerSample: Int)

/**
 * 어댑터가 앱에 알리는 이벤트.
 * 주의: 콜백은 어댑터 내부 스레드(녹음 스레드 등)에서 호출될 수 있다.
 * 화면(UI)을 바꾸려면 메인 스레드로 넘겨서 처리할 것.
 */
interface DeviceListener {
  /** 입출력 장치가 준비됨 (글라스는 CustomView 화면 준비 후) */
  fun onReady() {}
  /** 준비가 깨짐 (글라스 연결 끊김 등) */
  fun onNotReady(reason: String) {}
  /** 마이크 시작이 실제로 완료됨. 실제 PCM 형식을 함께 알려 준다. */
  fun onMicStarted(format: PcmFormat) {}
  /** 마이크 종료가 실제로 완료됨 */
  fun onMicStopped() {}
  /** 오류 또는 끊김 */
  fun onError(message: String) {}
  /** 출력 장치(스피커, 이어폰, 글라스)가 바뀜 */
  fun onOutputDeviceChanged(name: String) {}
}

/**
 * 폰/글라스 입출력 창구. 앱은 이 인터페이스만 사용한다.
 * 지금은 SmartphoneAdapter, 글라스 어댑터는 실기기 확인 후 추가.
 */
interface DeviceAdapter {
  var listener: DeviceListener?

  /**
   * 마이크 시작. onFrame은 어댑터 내부 스레드에서 호출되며,
   * 넘겨주는 배열은 호출마다 새로 복사한 것이라 재사용되지 않는다.
   * 형식은 16kHz mono PCM16LE (onMicStarted로 실제 값 확인).
   */
  fun startMic(onFrame: (ByteArray) -> Unit)
  fun stopMic()

  fun playAudio(pcm: ByteArray, sampleRate: Int)
  fun stopPlayback()

  fun showText(title: String, body: String)

  fun release()
}
