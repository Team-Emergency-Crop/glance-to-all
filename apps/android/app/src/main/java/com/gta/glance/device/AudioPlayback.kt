package com.gta.glance.device

import java.util.concurrent.Executors

/** All methods are called on the playback worker. write must not block. */
internal interface PcmOutput {
  fun play()
  fun write(pcm: ByteArray, offset: Int, size: Int): Int
  fun pause()
  fun flush()
  fun release()
}

/** Owns the output on one worker; stop/release invalidate pending writes without waiting. */
internal class AudioPlayback(
  private val createOutput: (Int) -> PcmOutput,
  private val onError: (Exception) -> Unit,
  private val onCallbackError: (Exception) -> Unit,
) {
  private val lock = Object()
  private val worker = Executors.newSingleThreadExecutor()
  @Volatile private var generation = 0L
  private var released = false
  // Only the worker touches output and rate.
  private var output: PcmOutput? = null
  private var rate = 0

  fun play(pcm: ByteArray, sampleRate: Int) = synchronized(lock) {
    if (released) return@synchronized
    val ticket = generation
    val copy = pcm.copyOf()
    worker.execute {
      if (ticket != generation) return@execute
      try {
        require(sampleRate in 8000..96000) { "Unsupported PCM sample rate: $sampleRate" }
        require(copy.size % 2 == 0) { "PCM16 requires an even byte count" }
        if (copy.isEmpty()) return@execute
        if (output != null && rate != sampleRate) {
          cleanup()?.let { throw it }
        }
        if (ticket != generation) return@execute
        val current = output ?: createOutput(sampleRate).also {
          output = it
          rate = sampleRate
        }
        if (ticket != generation) return@execute
        current.play()
        var offset = 0
        while (offset < copy.size && ticket == generation) {
          val size = minOf(4096, copy.size - offset)
          val written = current.write(copy, offset, size)
          check(written in 0..size && written % 2 == 0) { "Audio output write failed: $written" }
          if (written == 0) {
            // A full non-blocking output is normal; wait instead of spinning, waking on stop.
            synchronized(lock) { if (ticket == generation) lock.wait(10) }
          } else {
            offset += written
          }
        }
      } catch (error: Exception) {
        synchronized(lock) { if (ticket == generation) generation++ }
        cleanup()?.let { if (it !== error) error.addSuppressed(it) }
        report(error)
      }
    }
  }

  fun stop() = synchronized(lock) {
    if (released) return@synchronized
    generation++
    lock.notifyAll()
    worker.execute { cleanup()?.let(::report) }
  }

  fun release() = synchronized(lock) {
    if (released) return@synchronized
    released = true
    generation++
    lock.notifyAll()
    worker.execute { cleanup()?.let(::report) }
    worker.shutdown()
  }

  private fun cleanup(): Exception? {
    val current = output ?: return null
    output = null
    var failure: Exception? = null
    for (action in listOf(current::pause, current::flush, current::release)) {
      try {
        action()
      } catch (error: Exception) {
        if (failure == null) failure = error else if (failure !== error) failure.addSuppressed(error)
      }
    }
    if (failure != null) {
      // Cleanup failure leaves hardware ownership uncertain: permanently reject further playback.
      synchronized(lock) {
        released = true
        generation++
        lock.notifyAll()
        worker.shutdown()
      }
    }
    return failure
  }

  private fun report(error: Exception) {
    try { onError(error) } catch (callbackError: Exception) {
      try { onCallbackError(callbackError) } catch (_: Exception) { /* Keep cleanup alive. */ }
    }
  }
}
