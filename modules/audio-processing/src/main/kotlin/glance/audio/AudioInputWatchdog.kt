package glance.audio

/** Thread-safe timing only; the adapter polls and owns capture stop, cleanup and timer scheduling. */
class AudioInputWatchdog(
    preparationTimeoutMs: Long,
    firstPcmTimeoutMs: Long,
    pcmGapTimeoutMs: Long,
    private val nanoTime: () -> Long = System::nanoTime,
) {
    enum class Stage { PREPARING, FIRST_PCM, PCM_GAP }
    class TimeoutException(val stage: Stage) : IllegalStateException("Audio input timed out: $stage")

    private val preparationNanos = toNanos(preparationTimeoutMs)
    private val firstPcmNanos = toNanos(firstPcmTimeoutMs)
    private val pcmGapNanos = toNanos(pcmGapTimeoutMs)
    private var current: AudioInputSession.Attempt? = null
    private var stage = Stage.PREPARING
    private var since = 0L
    private var pendingBytes = 0
    private var expired: TimeoutException? = null

    /** Call after session.start succeeds. A previous active attempt must be stopped first. */
    @Synchronized fun start(attempt: AudioInputSession.Attempt): Boolean {
        if (current != null) return false
        current = attempt
        stage = Stage.PREPARING
        since = nanoTime()
        pendingBytes = 0
        expired = null
        return true
    }

    /** Call after session.prepared succeeds, before starting delivery of this attempt's PCM. */
    @Synchronized fun prepared(attempt: AudioInputSession.Attempt): Boolean {
        if (current !== attempt || stage != Stage.PREPARING) return false
        val now = nanoTime()
        if (expiration(now) != null) return false
        stage = Stage.FIRST_PCM
        since = now
        return true
    }

    /** Count validated ingress bytes, not VAD completion. Partial/empty chunks do not extend time. */
    @Synchronized fun pcmReceived(attempt: AudioInputSession.Attempt, byteCount: Int): Boolean {
        if (current !== attempt || stage == Stage.PREPARING) return false
        require(byteCount >= 0) { "PCM byte count must not be negative" }
        val now = nanoTime()
        if (expiration(now) != null) return false
        val bytes = pendingBytes.toLong() + byteCount
        pendingBytes = (bytes % Pcm16.FRAME_BYTES).toInt()
        if (bytes >= Pcm16.FRAME_BYTES) {
            stage = Stage.PCM_GAP
            since = now
        }
        return true
    }

    /** Returns one failure per attempt. A late prepared/PCM callback cannot erase a timeout. */
    @Synchronized fun check(attempt: AudioInputSession.Attempt): TimeoutException? {
        if (current !== attempt) return null
        val failure = expiration(nanoTime()) ?: return null
        current = null
        return failure
    }

    /** Cancel before ordinary stop/cleanup; old timer callbacks must retain their original Attempt. */
    @Synchronized fun stop(attempt: AudioInputSession.Attempt): Boolean {
        if (current !== attempt) return false
        current = null
        return true
    }

    private fun expiration(now: Long): TimeoutException? {
        val limit = when (stage) {
            Stage.PREPARING -> preparationNanos
            Stage.FIRST_PCM -> firstPcmNanos
            Stage.PCM_GAP -> pcmGapNanos
        }
        if (expired == null && now - since >= limit) expired = TimeoutException(stage)
        return expired
    }

    private fun toNanos(ms: Long): Long {
        require(ms in 1..Long.MAX_VALUE / 1_000_000) { "Audio input timeout must be positive and fit nanoseconds" }
        return ms * 1_000_000
    }
}
