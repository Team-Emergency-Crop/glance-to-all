package glance.audio

import ai.onnxruntime.OnnxTensor
import ai.onnxruntime.OrtEnvironment
import ai.onnxruntime.OrtSession
import java.nio.FloatBuffer
import java.nio.LongBuffer

/** Silero V5 from vad-web 0.0.31. Serialized use; the owner must close after inference stops. */
class SileroVad(model: ByteArray) : FrameVad, AutoCloseable {
    private val environment = vadNativeCall { OrtEnvironment.getEnvironment() }
    private val options = vadNativeCall { OrtSession.SessionOptions() }
    private val session = try {
        vadNativeCall {
            options.setIntraOpNumThreads(1)
            options.setInterOpNumThreads(1)
            environment.createSession(model, options)
        }
    } catch (error: Exception) {
        closeVadResources(options)?.let(error::addSuppressed)
        throw error
    }
    private val boundary = SpeechBoundaryDetector()
    private var state = FloatArray(256)
    private val context = FloatArray(64)
    private var closed = false
    private var failed = false
    var speechProbability: Double? = null
        private set

    init {
        try {
            require(session.inputNames == setOf("input", "state", "sr") &&
                session.outputNames == setOf("output", "stateN")) { "Unexpected Silero model interface" }
        } catch (error: Exception) {
            closeVadResources(session, options)?.let(error::addSuppressed)
            throw error
        }
    }

    override fun process(samples: FloatArray): VadDecision {
        check(!closed && !failed) { "VAD is closed or failed" }
        require(samples.size == Pcm16.FRAME_SAMPLES && samples.all { it.isFinite() && it in -1f..1f }) {
            "Expected 512 normalized finite samples"
        }
        try {
            val input = context + samples
            vadNativeCall {
                OnnxTensor.createTensor(environment, FloatBuffer.wrap(input), longArrayOf(1, 576)).use { audio ->
                    OnnxTensor.createTensor(environment, FloatBuffer.wrap(state), longArrayOf(2, 1, 128)).use { memory ->
                        OnnxTensor.createTensor(environment, LongBuffer.wrap(longArrayOf(16000)), longArrayOf(1)).use { rate ->
                            session.run(mapOf("input" to audio, "state" to memory, "sr" to rate)).use { result ->
                                val output = result.get("output").get() as OnnxTensor
                                val next = result.get("stateN").get() as OnnxTensor
                                val probability = output.floatBuffer.get().toDouble()
                                val nextState = FloatArray(256)
                                val nextBuffer = next.floatBuffer
                                check(nextBuffer.remaining() == 256) { "Invalid Silero recurrent state" }
                                nextBuffer.get(nextState)
                                check(nextState.all { it.isFinite() }) { "Non-finite Silero recurrent state" }
                                val decision = boundary.process(probability)
                                state = nextState
                                samples.copyInto(context, 0, samples.size - context.size)
                                speechProbability = probability
                                return decision
                            }
                        }
                    }
                }
            }
        } catch (error: Exception) {
            failed = true
            throw error
        }
    }

    override fun reset() {
        check(!closed && !failed) { "VAD is closed or failed" }
        state.fill(0f)
        context.fill(0f)
        boundary.reset()
        speechProbability = null
    }

    override fun close() {
        if (closed) return
        closed = true
        closeVadResources(session, options)?.let { throw it }
        // OrtEnvironment is shared by the process, not owned by this VAD.
    }
}
