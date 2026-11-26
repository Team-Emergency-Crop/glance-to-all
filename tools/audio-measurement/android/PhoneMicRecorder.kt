package glance.measure

import android.annotation.SuppressLint
import android.content.Context
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.AudioTimestamp
import android.media.MediaRecorder
import java.io.BufferedOutputStream
import java.io.File

/**
 * S3 기준 녹음. 폰 내장 마이크의 PCM과 샘플별 실제 녹음 시각(BOOTTIME)을 저장한다.
 * RECORD_AUDIO 권한을 받은 뒤 사용한다. 결과: <name>.pcm, <name>.ts.csv
 */
class PhoneMicRecorder(private val context: Context, private val directory: File, private val name: String) {
  @Volatile private var running = false
  private var thread: Thread? = null
  @Volatile var error: Exception? = null
    private set

  fun start() {
    check(thread == null) { "한 번만 시작할 수 있다" }
    require(name.matches(Regex("[A-Za-z0-9_.-]+"))) { "name에는 영문·숫자·_.-만 쓴다: $name" }
    directory.mkdirs()
    running = true
    thread = Thread({ record() }, "measure-phone-mic").apply { start() }
  }

  /** 끝날 때까지 기다린다. error가 null이 아니면 그 녹음은 버린다. */
  fun stop() {
    running = false
    thread?.join()
  }

  @SuppressLint("MissingPermission")
  private fun record() {
    var record: AudioRecord? = null
    try {
      val pcmFile = File(directory, "$name.pcm")
      val timeFile = File(directory, "$name.ts.csv")
      check(!pcmFile.exists() && !timeFile.exists()) { "이미 있는 기록을 덮어쓰지 않는다: $name" }

      val minimum = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
      val recorder = AudioRecord(
        MediaRecorder.AudioSource.MIC, RATE, AudioFormat.CHANNEL_IN_MONO,
        AudioFormat.ENCODING_PCM_16BIT, maxOf(minimum, RATE), // 0.5초
      )
      record = recorder
      check(recorder.state == AudioRecord.STATE_INITIALIZED) { "폰 마이크 초기화 실패" }
      val builtIn = context.getSystemService(AudioManager::class.java)
        .getDevices(AudioManager.GET_DEVICES_INPUTS)
        .firstOrNull { it.type == AudioDeviceInfo.TYPE_BUILTIN_MIC }
      check(builtIn != null && recorder.setPreferredDevice(builtIn)) { "내장 마이크로 고정할 수 없음" }

      BufferedOutputStream(pcmFile.outputStream()).use { pcm ->
        timeFile.bufferedWriter().use { times ->
          times.write("frame_position,t_boottime_ns,frames_read,device_type\n")
          recorder.startRecording()
          val buffer = ByteArray(1024)
          val timestamp = AudioTimestamp()
          var framesRead = 0L
          var nextTimestamp = RATE / 2L
          while (running) {
            val size = recorder.read(buffer, 0, buffer.size)
            check(size >= 0) { "폰 마이크 read 오류: $size" }
            pcm.write(buffer, 0, size)
            framesRead += size / 2
            if (framesRead >= nextTimestamp) {
              nextTimestamp = framesRead + RATE / 2
              if (recorder.getTimestamp(timestamp, AudioTimestamp.TIMEBASE_BOOTTIME) == AudioRecord.SUCCESS) {
                val device = recorder.routedDevice?.type ?: -1
                times.write("${timestamp.framePosition},${timestamp.nanoTime},$framesRead,$device\n")
              }
            }
          }
        }
      }
    } catch (cause: Exception) {
      error = cause
    } finally {
      try { record?.stop() } catch (_: IllegalStateException) {}
      record?.release()
    }
  }

  private companion object { const val RATE = 16000 }
}
