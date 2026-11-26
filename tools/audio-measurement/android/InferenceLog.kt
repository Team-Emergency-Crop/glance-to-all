package glance.measure

import java.io.File

/**
 * VAD 추론 한 번의 시간을 모은다. 큐 상한은 도착 기록과 이 시간을 함께 봐야 정할 수 있다.
 * 추론을 실행하는 스레드 하나에서만 쓴다.
 */
class InferenceLog(private val clockNanos: () -> Long) {
  private val micros = ArrayList<Long>()

  fun <T> measure(block: () -> T): T {
    val start = clockNanos()
    try {
      return block()
    } finally {
      micros.add((clockNanos() - start) / 1000)
    }
  }

  fun save(file: File) {
    require(!file.exists()) { "이미 있는 기록을 덮어쓰지 않는다: ${file.name}" }
    file.writeText("infer_us\n" + micros.joinToString("") { "$it\n" })
  }
}
