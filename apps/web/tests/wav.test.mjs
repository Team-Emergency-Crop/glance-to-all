import assert from "node:assert/strict";
import { test } from "node:test";
import { encodeMonoWav, float32ToPcm16 } from "../src/vad/wav.ts";

test("PCM16 clips and quantizes amplitudes without changing the input", () => {
  const samples = new Float32Array([-2, -1, -0.5, 0, 0.5, 1, 2]);
  const original = samples.slice();
  const pcm = float32ToPcm16(samples);
  const view = new DataView(pcm);
  assert.deepEqual(Array.from({ length: samples.length }, (_, index) => view.getInt16(index * 2, true)),
    [-32768, -32768, -16384, 0, 16384, 32767, 32767]);
  assert.deepEqual(samples, original);
  assert.equal(pcm.byteLength, samples.length * 2);
  assert.deepEqual([...new Uint8Array(pcm).slice(0, 4)], [0, 128, 0, 128]);
});

test("16kHz mono WAV declares PCM16, exact payload length and one-second duration", () => {
  const pcm = float32ToPcm16(new Float32Array(16000).fill(0.25));
  const wav = encodeMonoWav(pcm, 16000);
  const view = new DataView(wav);
  const text = (offset, length) => new TextDecoder().decode(new Uint8Array(wav, offset, length));
  assert.equal(wav.byteLength, 32044);
  assert.equal(text(0, 4), "RIFF");
  assert.equal(view.getUint32(4, true), wav.byteLength - 8);
  assert.equal(text(8, 8), "WAVEfmt ");
  assert.equal(view.getUint32(16, true), 16);
  assert.equal(view.getUint16(20, true), 1);
  assert.equal(view.getUint16(22, true), 1);
  assert.equal(view.getUint32(24, true), 16000);
  assert.equal(view.getUint32(28, true), 32000);
  assert.equal(view.getUint16(32, true), 2);
  assert.equal(view.getUint16(34, true), 16);
  assert.equal(text(36, 4), "data");
  assert.equal(view.getUint32(40, true), 32000);
  assert.equal(view.getUint32(40, true) / view.getUint32(28, true), 1);
  assert.deepEqual(new Uint8Array(wav, 44), new Uint8Array(pcm));
});

test("WAV preserves the declared rate and PCM bytes without resampling or padding", () => {
  const pcm = Uint8Array.from([0, 128, 0, 0, 255, 127]).buffer;
  const wav = encodeMonoWav(pcm, 48000);
  const view = new DataView(wav);
  assert.equal(view.getUint32(24, true), 48000);
  assert.equal(view.getUint32(28, true), 96000);
  assert.equal(wav.byteLength, 50);
  assert.deepEqual(new Uint8Array(wav, 44), new Uint8Array(pcm));
});

test("invalid audio cannot produce a downloadable WAV", () => {
  assert.throws(() => float32ToPcm16(new Float32Array()), /샘플/);
  for (const value of [NaN, Infinity, -Infinity]) {
    assert.throws(() => float32ToPcm16(new Float32Array([value])), /샘플/);
  }
  for (const sampleRate of [0, -1, 16000.5, NaN, Infinity, 0x80000000]) {
    assert.throws(() => encodeMonoWav(new ArrayBuffer(2), sampleRate), /샘플레이트/);
  }
  for (const length of [0, 1, 3]) {
    assert.throws(() => encodeMonoWav(new ArrayBuffer(length), 16000), /길이/);
  }
});
