export const OUTPUT_LIMITS = Object.freeze({
  headerBytes: 4096, phraseBytes: 10 * 1024 * 1024,
  heldBytes: 32 * 1024 * 1024, items: 256, scheduled: 3,
});
/** Longest subtitle text kept from a chunk header (Core caps it at the same length). */
export const CAPTION_MAX_CHARS = 300;
export const validId = value => typeof value === "string" && value.length > 0 && value.length <= 128;
const integer = value => Number.isSafeInteger(value) && value >= 0;

/**
 * Bytes → JSON text. Uses strict UTF-8 when the runtime has TextDecoder; otherwise accepts ASCII only,
 * because Core's header fields (UUIDs, mime type, numbers, timing keys) are ASCII. Never guesses non-ASCII.
 */
export function decodeHeaderText(bytes, Decoder = globalThis.TextDecoder) {
  if (typeof Decoder === "function") return new Decoder("utf-8", { fatal: true }).decode(bytes);
  let text = "";
  for (const byte of bytes) {
    if (byte > 0x7f) throw new Error("Non-ASCII Core audio header needs TextDecoder");
    text += String.fromCharCode(byte);
  }
  return text;
}

/** Core's [uint32 BE JSON length][UTF-8 JSON][RIFF WAV], mono PCM16LE. */
export function decodeCoreAudioFrame(frame) {
  if (!(frame instanceof ArrayBuffer) || frame.byteLength < 4
    || frame.byteLength > 4 + OUTPUT_LIMITS.headerBytes + OUTPUT_LIMITS.phraseBytes) {
    throw new Error("Invalid Core audio frame size");
  }
  const view = new DataView(frame);
  const length = view.getUint32(0, false), wav = 4 + length;
  if (!length || length > OUTPUT_LIMITS.headerBytes || wav + 44 > frame.byteLength) {
    throw new Error("Invalid Core audio header length");
  }
  const h = JSON.parse(decodeHeaderText(new Uint8Array(frame, 4, length)));
  if (!h || Array.isArray(h) || !validId(h.session_id) || !validId(h.turn_id)
    || !integer(h.chunk_seq) || h.mime_type !== "audio/wav"
    || !integer(h.sample_rate_hz) || h.sample_rate_hz < 8000 || h.sample_rate_hz > 96000
    || !integer(h.sample_count) || !h.sample_count
    || !Number.isFinite(h.duration_ms)
    || Math.abs(h.duration_ms - h.sample_count * 1000 / h.sample_rate_hz) > 0.01
    || frame.byteLength - wav > OUTPUT_LIMITS.phraseBytes) throw new Error("Invalid Core audio metadata");

  const tag = offset => String.fromCharCode(view.getUint8(offset), view.getUint8(offset + 1),
    view.getUint8(offset + 2), view.getUint8(offset + 3));
  if (tag(wav) !== "RIFF" || tag(wav + 8) !== "WAVE"
    || view.getUint32(wav + 4, true) + 8 !== frame.byteLength - wav) throw new Error("Invalid RIFF length or type");
  let format = false, dataOffset = -1, dataLength = 0;
  for (let offset = wav + 12; offset < frame.byteLength;) {
    if (offset + 8 > frame.byteLength) throw new Error("Truncated WAV chunk");
    const size = view.getUint32(offset + 4, true), body = offset + 8;
    if (body + size + size % 2 > frame.byteLength) throw new Error("Invalid WAV chunk length");
    if (tag(offset) === "fmt ") {
      if (format || size < 16 || view.getUint16(body, true) !== 1
        || view.getUint16(body + 2, true) !== 1
        || view.getUint32(body + 4, true) !== h.sample_rate_hz
        || view.getUint32(body + 8, true) !== h.sample_rate_hz * 2
        || view.getUint16(body + 12, true) !== 2 || view.getUint16(body + 14, true) !== 16) {
        throw new Error("WAV must be mono PCM16LE matching Core metadata");
      }
      format = true;
    } else if (tag(offset) === "data") {
      if (dataOffset !== -1 || size !== h.sample_count * 2) throw new Error("Invalid WAV sample count");
      dataOffset = body;
      dataLength = size;
    }
    offset = body + size + size % 2;
  }
  if (!format || dataOffset < 0) throw new Error("Missing WAV fmt or data chunk");
  // Own the bytes: callers may reuse the incoming frame after receive() returns.
  return { sessionId: h.session_id, turnId: h.turn_id, index: h.chunk_seq,
    sampleRate: h.sample_rate_hz, pcm: frame.slice(dataOffset, dataOffset + dataLength), timings: h.timings,
    // Optional phrase this chunk speaks (subtitle). Core sends it \uXXXX-escaped so the header stays ASCII.
    text: typeof h.text === "string" && h.text.trim() ? h.text.trim().slice(0, CAPTION_MAX_CHARS) : null };
}

export function outputSampleCount(pcm, from, to) {
  if (!(pcm instanceof ArrayBuffer) || !pcm.byteLength || pcm.byteLength % 2
    || pcm.byteLength > OUTPUT_LIMITS.phraseBytes
    || !Number.isInteger(from) || from < 8000 || from > 96000
    || !Number.isInteger(to) || to < 8000 || to > 96000) throw new Error("Invalid PCM or sample rate");
  const count = Math.max(1, Math.round(pcm.byteLength / 2 * to / from));
  if (count * 4 > OUTPUT_LIMITS.heldBytes) throw new Error("Resampled audio exceeds capacity");
  return count;
}

/** Linear interpolation used by the team's AIUI probe; reads little-endian explicitly. */
export function resamplePcm16(pcm, from, to) {
  const output = new Float32Array(outputSampleCount(pcm, from, to));
  const view = new DataView(pcm), samples = pcm.byteLength / 2, ratio = from / to;
  for (let i = 0; i < output.length; i++) {
    const position = Math.min(i * ratio, samples - 1), left = Math.floor(position);
    const a = view.getInt16(left * 2, true), b = view.getInt16(Math.min(left + 1, samples - 1) * 2, true);
    output[i] = (a + (b - a) * (position - left)) / 32768;
  }
  return output;
}
