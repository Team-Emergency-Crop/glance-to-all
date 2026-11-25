package glance.audio

/** Matches vad-web 0.0.31 with the project's fixed 16 kHz / 512-sample tuning. */
class SpeechBoundaryDetector {
    private var speaking = false
    private var confirmed = false
    private var speechFrames = 0
    private var quietFrames = 0

    fun process(probability: Double): VadDecision {
        require(probability.isFinite() && probability in 0.0..1.0) { "Invalid speech probability" }
        val positive = probability >= 0.3
        val starts = positive && !speaking
        if (positive) {
            speaking = true
            speechFrames++
            quietFrames = 0
        }
        // Web floors durations: 400/32 = 12 frames, 1400/32 = 43 frames.
        val confirms = speaking && speechFrames == 12 && !confirmed
        if (confirms) confirmed = true
        val ends = speaking && probability < 0.25 && ++quietFrames >= 43
        if (ends) reset()
        return VadDecision(starts, confirms, ends)
    }

    fun reset() {
        speaking = false
        confirmed = false
        speechFrames = 0
        quietFrames = 0
    }
}
