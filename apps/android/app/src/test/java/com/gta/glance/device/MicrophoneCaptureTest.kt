package com.gta.glance.device

import java.util.concurrent.CountDownLatch
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import org.junit.After
import org.junit.Assert.*
import org.junit.Test

class MicrophoneCaptureTest {
  private val captures = mutableListOf<MicrophoneCapture>()

  @After fun cleanup() { captures.forEach { it.release() } }

  private class FakeRecorder : PcmRecorder {
    var onStart: () -> Unit = {}
    var onRead: (ByteArray) -> Int = { 0 }
    var onStop: () -> Unit = {}
    var onRelease: () -> Unit = {}
    val releases = AtomicInteger()
    override fun start() = onStart()
    override fun read(buffer: ByteArray) = onRead(buffer)
    override fun stop() = onStop()
    override fun release() { releases.incrementAndGet(); onRelease() }
  }

  private data class Event(val kind: String, val id: Long, val error: Exception? = null)

  private class Events : DeviceListener {
    val values = LinkedBlockingQueue<Event>()
    override fun onMicStarted(attemptId: Long, format: PcmFormat) {
      assertEquals(PcmFormat(16000, 1, 16), format)
      values.add(Event("started", attemptId))
    }
    override fun onMicError(attemptId: Long, error: Exception) {
      values.add(Event("error", attemptId, error))
    }
    override fun onMicStopped(attemptId: Long, cleanupError: Exception?) {
      values.add(Event("stopped", attemptId, cleanupError))
    }
    fun expect(kind: String, id: Long): Event {
      val event = values.poll(5, TimeUnit.SECONDS)
      assertNotNull("Missing $kind for $id", event)
      assertEquals(kind, event!!.kind)
      assertEquals(id, event.id)
      return event
    }
  }

  private fun capture(factory: () -> PcmRecorder) = MicrophoneCapture(factory) {
    throw AssertionError("Unexpected listener exception", it)
  }.also { captures.add(it) }

  private fun CountDownLatch.reached() { assertTrue(await(5, TimeUnit.SECONDS)) }

  @Test fun startFailureReleasesNotifiesOnceAndAllowsRetry() {
    val broken = FakeRecorder().apply { onStart = { error("start failed") } }
    val next = FakeRecorder()
    val sources = LinkedBlockingQueue(listOf(broken, next))
    val mic = capture { sources.remove() }
    val events = Events()
    assertTrue(mic.start(1, events) {})
    assertEquals("start failed", events.expect("error", 1).error!!.message)
    events.expect("stopped", 1)
    assertEquals(1, broken.releases.get())
    mic.stop(1)
    assertTrue(mic.start(2, events) {})
    events.expect("started", 2)
    mic.stop(2)
    events.expect("stopped", 2)
    assertEquals(1, next.releases.get())
    assertTrue(events.values.isEmpty())
  }

  @Test fun creationFailureStillReportsTermination() {
    val mic = capture { throw SecurityException("permission denied") }
    val events = Events()
    assertTrue(mic.start(1, events) {})
    assertTrue(events.expect("error", 1).error is SecurityException)
    assertNull(events.expect("stopped", 1).error)
  }

  @Test fun readFailureReleasesAndNextAttemptDeliversFrames() {
    val broken = FakeRecorder().apply { onRead = { -3 } }
    val next = FakeRecorder().apply { onRead = { it[0] = 42; 2 } }
    val sources = LinkedBlockingQueue(listOf(broken, next))
    val mic = capture { sources.remove() }
    val events = Events()
    assertTrue(mic.start(1, events) {})
    events.expect("started", 1)
    events.expect("error", 1)
    events.expect("stopped", 1)
    assertEquals(1, broken.releases.get())
    val frames = LinkedBlockingQueue<ByteArray>()
    assertTrue(mic.start(2, events) { frames.add(it); mic.stop(2) })
    events.expect("started", 2)
    events.expect("stopped", 2)
    assertArrayEquals(byteArrayOf(42, 0), frames.remove())
    assertTrue(events.values.isEmpty())
  }

  @Test fun stopDoesNotWaitAndRestartIsRejectedUntilOldReadFinishes() {
    val reading = CountDownLatch(1)
    val finishRead = CountDownLatch(1)
    val first = FakeRecorder().apply {
      onRead = { reading.countDown(); finishRead.reached(); -3 }
    }
    val sources = LinkedBlockingQueue(listOf(first, FakeRecorder()))
    val mic = capture { sources.remove() }
    val events = Events()
    assertTrue(mic.start(1, events) { fail("Frame after stop") })
    events.expect("started", 1)
    reading.reached()
    val stopReturned = CountDownLatch(1)
    Thread { mic.stop(1); stopReturned.countDown() }.start()
    try {
      stopReturned.reached()
      assertFalse(mic.start(2, events) {})
      assertEquals(0, first.releases.get())
      assertTrue(events.values.isEmpty())
    } finally { finishRead.countDown() }
    events.expect("stopped", 1)
    assertTrue(mic.start(2, events) {})
    events.expect("started", 2)
    mic.stop(1) // 이전 시도의 지연된 중지 요청은 새 녹음을 끝내지 않는다.
    assertFalse(mic.start(3, events) {})
    mic.stop(2)
    events.expect("stopped", 2)
    assertTrue(events.values.isEmpty())
  }

  @Test fun stopDuringPreparationReleasesWithoutStarting() {
    val preparing = CountDownLatch(1)
    val prepared = CountDownLatch(1)
    val source = FakeRecorder().apply { onStart = { fail("Cancelled preparation started") } }
    val mic = capture { preparing.countDown(); prepared.reached(); source }
    val events = Events()
    assertTrue(mic.start(1, events) {})
    preparing.reached()
    mic.stop(1)
    prepared.countDown()
    events.expect("stopped", 1)
    assertEquals(1, source.releases.get())
    assertTrue(events.values.isEmpty())
  }

  @Test fun stopDuringNativeStartDoesNotAnnounceStarted() {
    val starting = CountDownLatch(1)
    val started = CountDownLatch(1)
    val stopped = AtomicInteger()
    val source = FakeRecorder().apply {
      onStart = { starting.countDown(); started.reached() }
      onStop = { stopped.incrementAndGet() }
      onRead = { fail("Cancelled start read PCM"); 0 }
    }
    val mic = capture { source }
    val events = Events()
    assertTrue(mic.start(1, events) {})
    starting.reached()
    mic.stop(1)
    started.countDown()
    events.expect("stopped", 1)
    assertEquals(1, stopped.get())
    assertEquals(1, source.releases.get())
    assertTrue(events.values.isEmpty())
  }

  @Test fun frameExceptionIsReportedAndRecorderIsReleased() {
    val source = FakeRecorder().apply { onRead = { 2 } }
    val mic = capture { source }
    val events = Events()
    assertTrue(mic.start(1, events) { throw IllegalArgumentException("consumer failed") })
    events.expect("started", 1)
    assertEquals("consumer failed", events.expect("error", 1).error!!.message)
    events.expect("stopped", 1)
    assertEquals(1, source.releases.get())
  }

  @Test fun errorCallbackCanStopWithoutWaitingOrDuplicatingTermination() {
    val mic = capture { FakeRecorder().apply { onRead = { -6 } } }
    val events = Events()
    val listener = object : DeviceListener by events {
      override fun onMicError(attemptId: Long, error: Exception) {
        mic.stop(attemptId)
        events.onMicError(attemptId, error)
      }
    }
    assertTrue(mic.start(1, listener) {})
    events.expect("started", 1)
    events.expect("error", 1)
    events.expect("stopped", 1)
    assertTrue(events.values.isEmpty())
  }

  @Test fun stoppedWaitsForReleaseAndAllowsRestartFromCallback() {
    val releasing = CountDownLatch(1)
    val released = CountDownLatch(1)
    val source = FakeRecorder().apply {
      onRelease = { releasing.countDown(); released.reached() }
    }
    val sources = LinkedBlockingQueue(listOf(source, FakeRecorder()))
    val mic = capture { sources.remove() }
    val events = Events()
    val listener = object : DeviceListener by events {
      override fun onMicStopped(attemptId: Long, cleanupError: Exception?) {
        events.onMicStopped(attemptId, cleanupError)
        assertTrue(mic.start(2, events) {})
      }
    }
    assertTrue(mic.start(1, listener) {})
    events.expect("started", 1)
    mic.stop(1)
    releasing.reached()
    assertFalse(mic.start(2, events) {})
    assertTrue(events.values.isEmpty())
    released.countDown()
    events.expect("stopped", 1)
    events.expect("started", 2)
    mic.stop(2)
    events.expect("stopped", 2)
  }

  @Test fun cleanupFailureStillReleasesAndBlocksRestart() {
    val source = FakeRecorder().apply {
      onStop = { error("stop failed") }
      onRelease = { error("release failed") }
    }
    val mic = capture { source }
    val events = Events()
    assertTrue(mic.start(1, events) {})
    events.expect("started", 1)
    mic.stop(1)
    events.expect("error", 1)
    val error = events.expect("stopped", 1).error!!
    assertEquals("stop failed", error.message)
    assertEquals("release failed", error.suppressed.single().message)
    assertEquals(1, source.releases.get())
    assertFalse(mic.start(2, events) {})
  }

  @Test fun releaseIsTerminalAndDoesNotDoubleNotify() {
    val source = FakeRecorder()
    val mic = capture { source }
    val events = Events()
    assertTrue(mic.start(1, events) {})
    events.expect("started", 1)
    mic.release()
    mic.release()
    mic.stop(1)
    events.expect("stopped", 1)
    assertEquals(1, source.releases.get())
    assertFalse(mic.start(2, events) {})
    assertTrue(events.values.isEmpty())
  }

  @Test fun brokenErrorListenerDoesNotPreventStopped() {
    val callbackErrors = LinkedBlockingQueue<Exception>()
    val mic = MicrophoneCapture({ throw SecurityException() }, { callbackErrors.add(it) })
      .also { captures.add(it) }
    val events = Events()
    val listener = object : DeviceListener by events {
      override fun onMicError(attemptId: Long, error: Exception) { error("listener failed") }
    }
    assertTrue(mic.start(1, listener) {})
    events.expect("stopped", 1)
    assertEquals("listener failed", callbackErrors.remove().message)
  }
}
