package com.gta.glance.device

import java.util.concurrent.CountDownLatch
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import org.junit.Assert.*
import org.junit.Test

class AudioPlaybackTest {
  private fun CountDownLatch.awaitDone() = assertTrue("worker timed out", await(3, TimeUnit.SECONDS))

  private class Output : PcmOutput {
    val closed = CountDownLatch(1)
    val writes = LinkedBlockingQueue<ByteArray>()
    val calls = mutableListOf<String>()
    var start: () -> Unit = {}
    var writer: (Int) -> Int = { it }
    var pauseAction: () -> Unit = {}
    override fun play() { calls.add("play"); start() }
    override fun write(pcm: ByteArray, offset: Int, size: Int): Int {
      calls.add("write")
      val n = writer(size)
      if (n > 0 && n <= size) writes.add(pcm.copyOfRange(offset, offset + n))
      return n
    }
    override fun pause() { calls.add("pause"); pauseAction() }
    override fun flush() { calls.add("flush") }
    override fun release() { calls.add("release"); closed.countDown() }
  }

  private class Harness(val factory: (Int) -> PcmOutput) : AutoCloseable {
    val errors = LinkedBlockingQueue<Exception>()
    val player = AudioPlayback(factory, { errors.add(it) }, { errors.add(it) })
    override fun close() = player.release()
    fun error(): Exception = errors.poll(3, TimeUnit.SECONDS) ?: error("missing error")
  }

  @Test fun partialWritesPreserveBytesAndReleaseOnce() {
    val output = Output().apply { writer = { minOf(2, it) } }
    Harness { output }.use { h ->
      h.player.play(byteArrayOf(1, 2, 3, 4), 24000)
      assertArrayEquals(byteArrayOf(1, 2), output.writes.poll(3, TimeUnit.SECONDS))
      assertArrayEquals(byteArrayOf(3, 4), output.writes.poll(3, TimeUnit.SECONDS))
      h.player.release()
      h.player.release()
      output.closed.awaitDone()
      assertEquals(listOf("play", "write", "write", "pause", "flush", "release"), output.calls)
      assertTrue(h.errors.isEmpty())
    }
  }

  @Test fun zeroWritesCanBeStoppedAndNextPlaybackUsesNewOutput() {
    val attempted = CountDownLatch(1)
    val first = Output().apply { writer = { attempted.countDown(); 0 } }
    val second = Output()
    val count = AtomicInteger()
    Harness { if (count.getAndIncrement() == 0) first else second }.use { h ->
      h.player.play(ByteArray(8), 24000)
      attempted.awaitDone()
      h.player.stop()
      h.player.play(byteArrayOf(7, 8), 24000)
      first.closed.awaitDone()
      assertArrayEquals(byteArrayOf(7, 8), second.writes.poll(3, TimeUnit.SECONDS))
      h.player.release()
      second.closed.awaitDone()
      assertTrue(h.errors.isEmpty())
    }
  }

  @Test fun stopDuringCreationDropsOldAndQueuedAudio() {
    val entered = CountDownLatch(1)
    val unblock = CountDownLatch(1)
    val output = Output()
    Harness { entered.countDown(); unblock.awaitDone(); output }.use { h ->
      try {
        h.player.play(ByteArray(2), 24000)
        entered.awaitDone()
        h.player.play(ByteArray(2), 24000)
        h.player.stop()
      } finally { unblock.countDown() }
      output.closed.awaitDone()
      assertEquals(listOf("pause", "flush", "release"), output.calls)
    }
  }

  @Test fun releaseWaitsForWorkerBeforeTouchingOutputAndRejectsNewCalls() {
    val entered = CountDownLatch(1)
    val unblock = CountDownLatch(1)
    val output = Output().apply { writer = { entered.countDown(); unblock.awaitDone(); it } }
    val created = AtomicInteger()
    Harness { created.incrementAndGet(); output }.use { h ->
      try {
        h.player.play(ByteArray(8), 24000)
        entered.awaitDone()
        h.player.release()
        h.player.play(ByteArray(2), 24000)
        h.player.stop()
        assertEquals(1L, output.closed.count)
      } finally { unblock.countDown() }
      output.closed.awaitDone()
      assertEquals(1, created.get())
      assertEquals(listOf("play", "write", "pause", "flush", "release"), output.calls)
    }
  }

  @Test fun constructionFailureReportedAndLaterRequestCanRetry() {
    val output = Output()
    val count = AtomicInteger()
    Harness { if (count.getAndIncrement() == 0) error("create") else output }.use { h ->
      h.player.play(ByteArray(2), 24000)
      assertEquals("create", h.error().message)
      h.player.play(ByteArray(2), 24000)
      assertNotNull(output.writes.poll(3, TimeUnit.SECONDS))
      h.player.release()
      output.closed.awaitDone()
    }
  }

  @Test fun playAndWriteFailuresReleaseAndReportOnce() {
    for (stage in listOf("play", "write", "negative", "oversize", "odd")) {
      val output = Output().apply {
        if (stage == "play") start = { error(stage) }
        writer = { when (stage) {
          "write" -> error(stage)
          "negative" -> -6
          "oversize" -> it + 2
          "odd" -> 1
          else -> it
        } }
      }
      Harness { output }.use { h ->
        h.player.play(ByteArray(4), 24000)
        h.error()
        output.closed.awaitDone()
        assertEquals(1, output.calls.count { it == "release" })
        assertTrue(h.errors.isEmpty())
      }
    }
  }

  @Test fun cleanupFailureStillFlushesAndReleasesButDisablesRestart() {
    val output = Output().apply { pauseAction = { error("pause") } }
    val created = AtomicInteger()
    Harness { created.incrementAndGet(); output }.use { h ->
      h.player.play(ByteArray(2), 24000)
      assertNotNull(output.writes.poll(3, TimeUnit.SECONDS))
      h.player.stop()
      assertEquals("pause", h.error().message)
      h.player.play(ByteArray(2), 24000)
      h.player.release()
      output.closed.awaitDone()
      assertEquals(1, created.get())
      assertEquals(listOf("pause", "flush", "release"), output.calls.takeLast(3))
    }
  }

  @Test fun callerMutationDoesNotChangeQueuedPcm() {
    val entered = CountDownLatch(1)
    val unblock = CountDownLatch(1)
    val output = Output()
    Harness { entered.countDown(); unblock.awaitDone(); output }.use { h ->
      try {
        val pcm = byteArrayOf(1, 2)
        h.player.play(pcm, 48000)
        entered.awaitDone()
        pcm.fill(9)
      } finally { unblock.countDown() }
      assertArrayEquals(byteArrayOf(1, 2), output.writes.poll(3, TimeUnit.SECONDS))
      h.player.release()
      output.closed.awaitDone()
    }
  }

  @Test fun invalidPcmAndRateDoNotCreateOutput() {
    val created = AtomicInteger()
    Harness { created.incrementAndGet(); Output() }.use { h ->
      h.player.play(ByteArray(1), 24000)
      assertTrue(h.error() is IllegalArgumentException)
      h.player.play(ByteArray(2), -1)
      assertTrue(h.error() is IllegalArgumentException)
      assertEquals(0, created.get())
    }
  }

  @Test fun rateChangeClosesOldOutputBeforeCreatingNewOne() {
    val first = Output()
    val second = Output()
    Harness { rate -> if (rate == 24000) first else {
      assertEquals(0L, first.closed.count)
      second
    } }.use { h ->
      h.player.play(ByteArray(2), 24000)
      assertNotNull(first.writes.poll(3, TimeUnit.SECONDS))
      h.player.play(ByteArray(2), 48000)
      assertNotNull(second.writes.poll(3, TimeUnit.SECONDS))
      h.player.release()
      second.closed.awaitDone()
    }
  }

  @Test fun throwingErrorListenersDoNotPreventLaterPlayback() {
    val callbackError = CountDownLatch(1)
    val output = Output()
    val player = AudioPlayback({ output }, { error("listener") }, { callbackError.countDown(); error("logger") })
    try {
      player.play(ByteArray(1), 24000)
      callbackError.awaitDone()
      player.play(ByteArray(2), 24000)
      assertNotNull(output.writes.poll(3, TimeUnit.SECONDS))
    } finally { player.release() }
    output.closed.awaitDone()
  }

  @Test fun writeFailureDiscardsAlreadyQueuedRequests() {
    val entered = CountDownLatch(1)
    val unblock = CountDownLatch(1)
    val output = Output().apply { writer = { entered.countDown(); unblock.awaitDone(); -6 } }
    val next = Output()
    val created = AtomicInteger()
    Harness { if (created.getAndIncrement() == 0) output else next }.use { h ->
      try {
        h.player.play(ByteArray(2), 24000)
        entered.awaitDone()
        h.player.play(ByteArray(2), 24000)
      } finally { unblock.countDown() }
      h.error()
      h.player.play(byteArrayOf(7, 8), 24000)
      assertArrayEquals(byteArrayOf(7, 8), next.writes.poll(3, TimeUnit.SECONDS))
      h.player.release()
      next.closed.awaitDone()
      assertEquals(2, created.get())
      assertEquals(1, output.calls.count { it == "write" })
      assertEquals(1, next.calls.count { it == "write" })
    }
  }

  @Test fun zeroWriteRetriesWithoutLosingBytes() {
    val calls = AtomicInteger()
    val output = Output().apply { writer = { if (calls.getAndIncrement() == 0) 0 else it } }
    Harness { output }.use { h ->
      h.player.play(byteArrayOf(1, 2), 24000)
      assertArrayEquals(byteArrayOf(1, 2), output.writes.poll(3, TimeUnit.SECONDS))
      h.player.release()
      output.closed.awaitDone()
      assertEquals(2, calls.get())
      assertTrue(h.errors.isEmpty())
    }
  }
}
