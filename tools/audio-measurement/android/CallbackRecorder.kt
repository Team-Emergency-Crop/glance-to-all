package glance.measure

import java.io.BufferedOutputStream
import java.io.File
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.TimeUnit

/**
 * SDK 음성 콜백의 도착 시각·구간과 원본 PCM을 저장한다. Android·CXR-L에 의존하지 않는다.
 * 콜백에서는 시각 기록과 복사만 하고, 파일 쓰기는 별도 스레드가 맡는다.
 *
 * 앱에서는 clockNanos에 SystemClock::elapsedRealtimeNanos를 넣는다. PhoneMicRecorder와 같은 시계여야 한다.
 * 결과: <name>.csv(콜백), <name>.pcm(유효 바이트), <name>.events.csv(상태), <name>.meta.txt(조건·합계)
 */
class CallbackRecorder(
  directory: File,
  name: String,
  private val clockNanos: () -> Long,
  private val meta: Map<String, String> = emptyMap(),
  queueCapacity: Int = 8192,
) {
  private class Item(val row: String, val pcm: ByteArray?)

  private val csvFile = File(directory, "$name.csv")
  private val pcmFile = File(directory, "$name.pcm")
  private val eventsFile = File(directory, "$name.events.csv")
  private val metaFile = File(directory, "$name.meta.txt")
  private val queue = ArrayBlockingQueue<Item>(queueCapacity)
  private val lock = Any()
  private val events = ArrayList<String>()
  private var seq = 0L
  private var invalid = 0L
  private var dropped = 0L
  private var open = true
  @Volatile private var writeError: Exception? = null
  private val writer: Thread

  /** 재생 중이면 true. CommentaryPlayer의 상태 콜백에서 바꾼다. */
  @Volatile var playing = false
    set(value) {
      if (field != value) event(if (value) "playback_start" else "playback_stop")
      field = value
    }

  init {
    require(name.matches(Regex("[A-Za-z0-9_.-]+"))) { "name에는 영문·숫자·_.-만 쓴다: $name" }
    directory.mkdirs()
    for (file in listOf(csvFile, pcmFile, eventsFile, metaFile)) {
      require(!file.exists()) { "이미 있는 기록을 덮어쓰지 않는다: ${file.name}" }
    }
    writer = Thread({ write() }, "measure-writer").apply { start() }
  }

  /** IAudioStreamCbk.onAudioReceived의 첫 줄에서 그대로 호출한다. */
  fun onAudio(attempt: Long, data: ByteArray?, offset: Int, length: Int) {
    val arrival = clockNanos()
    val inRange = data != null && offset >= 0 && length >= 0 &&
      offset <= data.size && length <= data.size - offset
    val valid = when {
      data == null -> "null"
      !inRange -> "range"
      length == 0 -> "empty"
      length % 2 != 0 -> "odd" // 샘플 중간에서 잘린 조각. 바이트는 저장한다.
      else -> "ok"
    }
    val pcm = if (data != null && (valid == "ok" || valid == "odd")) {
      data.copyOfRange(offset, offset + length)
    } else {
      null
    }
    val arrayId = if (data == null) 0 else System.identityHashCode(data)
    val thread = clean(Thread.currentThread().name)
    synchronized(lock) {
      if (!open) return
      val callbackMicros = (clockNanos() - arrival) / 1000
      val row = "$seq,$attempt,$arrival,${data?.size ?: -1},$offset,$length,$valid,$arrayId,$thread," +
        "$callbackMicros,${if (playing) 1 else 0}"
      seq++
      if (valid != "ok") invalid++
      if (!queue.offer(Item(row, pcm))) dropped++
    }
  }

  /** 인증·연결·화면 준비·시작 요청·상태·오류 콜백을 시각과 함께 남긴다. */
  fun event(name: String, detail: String = "") {
    val line = "${clockNanos()},${clean(name)},${clean(detail)}"
    synchronized(lock) { if (open) events.add(line) }
  }

  /** 수음을 멈춘 뒤 한 번 호출한다. dropped가 0이 아니거나 예외가 나면 그 실행은 버린다. */
  fun close() {
    synchronized(lock) {
      if (!open) return
      open = false
    }
    writer.join()
    eventsFile.writeText("t_ns,event,detail\n" + events.joinToString("") { "$it\n" })
    val totals = mapOf("callbacks" to "$seq", "invalid" to "$invalid", "dropped" to "$dropped")
    metaFile.writeText((meta + totals).entries.joinToString("") { "${clean(it.key)}=${clean(it.value)}\n" })
    writeError?.let { throw it }
  }

  private fun write() {
    try {
      csvFile.bufferedWriter().use { csv ->
        BufferedOutputStream(pcmFile.outputStream()).use { pcm ->
          csv.write("seq,attempt,t_arrival_ns,data_size,offset,length,valid,array_id,thread,cb_us,playing\n")
          while (true) {
            val item = queue.poll(50, TimeUnit.MILLISECONDS)
            if (item == null) {
              if (synchronized(lock) { !open } && queue.isEmpty()) break
              continue
            }
            csv.write(item.row)
            csv.write("\n")
            item.pcm?.let { pcm.write(it) }
          }
        }
      }
    } catch (error: Exception) {
      writeError = error
    }
  }

  private fun clean(text: String) = text.replace(Regex("[,=\"\\r\\n]"), "_")
}
