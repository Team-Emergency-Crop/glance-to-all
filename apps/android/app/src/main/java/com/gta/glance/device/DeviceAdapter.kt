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
  fun onMicStarted(attemptId: Long, format: PcmFormat) {}
  /** 해당 시도의 자원 정리가 끝남. cleanupError가 있으면 같은 어댑터로 재시작하지 않는다. */
  fun onMicStopped(attemptId: Long, cleanupError: Exception?) {}
  /** 마이크 오류. 이 이벤트 이후에도 onMicStopped를 기다려야 한다. */
  fun onMicError(attemptId: Long, error: Exception) {}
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
   * 넘겨주는 배열은 호출마다 새로 복사한 것이라 재사용되지 않는다. 길이는 가변이다.
   * 형식은 16kHz mono PCM16LE (onMicStarted로 실제 값 확인).
   * 호출자가 재사용하지 않는 attemptId를 먼저 저장한 뒤 호출한다. 콜백은 반환 전에도 올 수 있다.
   * true이면 시작 실패를 포함해 onMicStopped를 한 번 보낸다.
   * false이면 다른 시도가 정리 중이거나 release/정리 실패한 상태이며 콜백을 보내지 않는다.
   * onFrame에서는 큐에 넣기만 하고, 추론이나 다른 오래 걸리는 작업을 하지 않는다.
   */
  fun startMic(attemptId: Long, onFrame: (ByteArray) -> Unit): Boolean
  /** 중지 요청만 한다. 늦은 이전 시도의 요청은 무시한다. */
  fun stopMic(attemptId: Long)

  /** mono PCM16LE를 비동기로 쓴다. 반환은 청취 완료가 아니다. 폰 어댑터는 배열을 복사한다. */
  fun playAudio(pcm: ByteArray, sampleRate: Int)
  /** 대기/진행 중 출력을 무효화하고 비동기로 정리한다. 일시정지·재개 용도가 아니다. */
  fun stopPlayback()

  fun showText(title: String, body: String)

  /** 새 입출력을 영구 차단하고 정리를 요청한다. 진행 중 입력의 onMicStopped는 비동기로 온다. */
  fun release()
}
