import { encodeMonoWav } from "../../../apps/web/src/vad/wav.ts";

export const ref = (turnId = "t1", sessionId = "s1", artworkContextVersion = 0) => ({ sessionId, turnId, artworkContextVersion });
// ascii: escape non-ASCII as \uXXXX like Core's json.dumps(ensure_ascii=True).
export function frame(index = 0, overrides = {}, pcm = new ArrayBuffer(480), editWav = wav => wav, ascii = false) {
  const rate = overrides.sample_rate_hz ?? 24000;
  const wav = editWav(encodeMonoWav(pcm, rate));
  let json = JSON.stringify({ session_id: "s1", turn_id: "t1", chunk_seq: index,
    mime_type: "audio/wav", sample_rate_hz: rate, sample_count: pcm.byteLength / 2,
    duration_ms: pcm.byteLength / 2 * 1000 / rate, ...overrides });
  if (ascii) json = json.replace(/[^\x00-\x7f]/g, c => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));
  const header = Buffer.from(json);
  const out = new Uint8Array(4 + header.length + wav.byteLength);
  new DataView(out.buffer).setUint32(0, header.length, false);
  out.set(header, 4);
  out.set(new Uint8Array(wav), 4 + header.length);
  return out.buffer;
}

export function fakeContext(rate = 44100) {
  return {
    sampleRate: rate, state: "running", currentTime: 0, destination: {}, sources: [],
    async resume() { this.state = "running"; this.onstatechange?.(); },
    async suspend() { this.state = "suspended"; this.onstatechange?.(); },
    async close() { this.state = "closed"; this.onstatechange?.(); },
    createBuffer(channels, length, sampleRate) {
      const samples = new Float32Array(length);
      return { length, sampleRate, duration: length / sampleRate, samples, getChannelData: () => samples };
    },
    createBufferSource() {
      const source = { stopped: false, disconnected: false,
        connect() {}, disconnect() { this.disconnected = true; },
        start(at) { this.at = at; },
        stop() { this.stopped = true; this.onended?.(); },
        end() { this.onended?.(); },
      };
      this.sources.push(source);
      return source;
    },
  };
}
