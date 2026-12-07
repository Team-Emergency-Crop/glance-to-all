import assert from "node:assert/strict";
import { test } from "node:test";
import { CAPTION_MAX_CHARS, decodeCoreAudioFrame, decodeHeaderText, resamplePcm16, OUTPUT_LIMITS } from "../audio-frame.js";
import { frame } from "./fixtures.js";

test("decodes Web-compatible WAV, owns the PCM and explicitly reads little-endian samples", () => {
  const pcm = new ArrayBuffer(6), v = new DataView(pcm);
  [-32768, 0, 32767].forEach((s, i) => v.setInt16(i * 2, s, true));
  const raw = frame(0, {}, pcm), decoded = decodeCoreAudioFrame(raw);
  new Uint8Array(raw).fill(0);
  assert.deepEqual([decoded.sessionId, decoded.turnId, decoded.index, decoded.sampleRate], ["s1", "t1", 0, 24000]);
  assert.deepEqual([...resamplePcm16(decoded.pcm, 24000, 24000)], [-1, 0, 32767 / 32768]);
});

test("RIFF scanner handles odd ancillary chunks and rejects truncated chunks and duplicate data", () => {
  const add = tag => wav => {
    const extra = Buffer.alloc(tag === "JUNK" ? 10 : 8);
    extra.write(tag); extra.writeUInt32LE(tag === "JUNK" ? 1 : 0, 4);
    const joined = Buffer.concat([Buffer.from(wav).subarray(0, 12), extra, Buffer.from(wav).subarray(12)]);
    joined.writeUInt32LE(joined.length - 8, 4);
    return joined.buffer.slice(joined.byteOffset, joined.byteOffset + joined.length);
  };
  assert.equal(decodeCoreAudioFrame(frame(0, {}, new ArrayBuffer(480), add("JUNK"))).pcm.byteLength, 480);
  assert.throws(() => decodeCoreAudioFrame(frame(0, {}, new ArrayBuffer(480), add("data"))));
  assert.throws(() => decodeCoreAudioFrame(frame().slice(0, -1)));
  assert.throws(() => decodeCoreAudioFrame(frame(0, {}, new ArrayBuffer(480), wav => {
    new DataView(wav).setUint32(40, 0xffffffff, true); return wav;
  })));
});

test("rejects invalid JSON/header bounds, metadata, non-PCM, channels, alignment and rates", () => {
  for (const overrides of [{ session_id: "" }, { turn_id: "" }, { chunk_seq: -1 },
    { duration_ms: 11 }, { sample_count: 1 }, { mime_type: "audio/mp3" }]) {
    assert.throws(() => decodeCoreAudioFrame(frame(0, overrides)));
  }
  for (const [offset, value] of [[20, 3], [22, 2], [32, 4], [34, 8], [28, 12], [24, 16000]]) {
    assert.throws(() => decodeCoreAudioFrame(frame(0, {}, new ArrayBuffer(480), wav => {
      new DataView(wav).setUint16(offset, value, true); return wav;
    })));
  }
  for (const length of [0, 4097, 0xffffffff]) {
    const raw = frame(); new DataView(raw).setUint32(0, length, false);
    assert.throws(() => decodeCoreAudioFrame(raw));
  }
  const badUtf8 = frame(); new Uint8Array(badUtf8)[4] = 0xff;
  assert.throws(() => decodeCoreAudioFrame(badUtf8));
  assert.throws(() => decodeCoreAudioFrame(new ArrayBuffer(3)));
  assert.throws(() => decodeCoreAudioFrame(new Uint8Array(4)));
});

test("without TextDecoder, ASCII Core headers still decode and non-ASCII bytes are rejected", () => {
  const original = globalThis.TextDecoder;
  try {
    globalThis.TextDecoder = undefined;
    assert.equal(decodeCoreAudioFrame(frame(3)).index, 3);
    const nonAscii = frame(0, { session_id: "세션" });
    assert.throws(() => decodeCoreAudioFrame(nonAscii), /needs TextDecoder/);
  } finally {
    globalThis.TextDecoder = original;
  }
  assert.equal(decodeHeaderText(Uint8Array.from([123, 125]), undefined), "{}");
  assert.equal(decodeCoreAudioFrame(frame(0, { session_id: "세션" })).sessionId, "세션");
});

test("resamples 24k to device rates preserving duration and interpolating values", () => {
  const pcm = new ArrayBuffer(48000);
  const view = new DataView(pcm);
  for (let i = 0; i < 24000; i++) view.setInt16(i * 2, 16384, true);
  for (const rate of [16000, 22050, 44100, 48000]) {
    const samples = resamplePcm16(pcm, 24000, rate);
    assert.equal(samples.length, rate);
    assert.ok(samples.every(s => s === 0.5));
  }
  const ramp = new ArrayBuffer(4);
  new DataView(ramp).setInt16(2, 16384, true);
  assert.deepEqual([...resamplePcm16(ramp, 24000, 48000)], [0, 0.25, 0.5, 0.5]);
  assert.throws(() => resamplePcm16(new ArrayBuffer(1), 24000, 44100));
  assert.throws(() => resamplePcm16(pcm, 0, 44100));
  assert.throws(() => resamplePcm16(new ArrayBuffer(OUTPUT_LIMITS.phraseBytes), 8000, 96000));
});

test("subtitle text arrives \\uXXXX-escaped, decodes without TextDecoder, and is optional", () => {
  const original = globalThis.TextDecoder;
  try {
    globalThis.TextDecoder = undefined;
    assert.equal(decodeCoreAudioFrame(frame(0, { text: " 아테나 여신상입니다. " }, undefined, undefined, true)).text, "아테나 여신상입니다.");
  } finally {
    globalThis.TextDecoder = original;
  }
  assert.equal(decodeCoreAudioFrame(frame(0)).text, null);
  assert.equal(decodeCoreAudioFrame(frame(0, { text: 5 })).text, null);
  assert.equal(decodeCoreAudioFrame(frame(0, { text: "가".repeat(400) })).text.length, CAPTION_MAX_CHARS);
});
