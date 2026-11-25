// Uses the installed, pinned Web implementation as the reference; writes local test data only.
import { createRequire } from 'node:module';
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { resolve, join } from 'node:path';
import { createHash } from 'node:crypto';

const [webDirectory, wavPath, outputDirectory] = process.argv.slice(2);
if (!outputDirectory) throw new Error('Usage: node export-web-vad-reference.mjs <apps/web> <16k-mono-PCM16.wav> <output-directory>');
const require = createRequire(join(resolve(webDirectory), 'package.json'));
const packagePath = require.resolve('@ricky0123/vad-web/package.json');
if (JSON.parse(readFileSync(packagePath)).version !== '0.0.31') throw new Error('Expected vad-web 0.0.31');
const { FrameProcessor } = require('@ricky0123/vad-web/dist/frame-processor.js');
const { Silero } = require('@ricky0123/vad-web/dist/models/silero.js');
const ort = require('onnxruntime-web/wasm');
ort.env.wasm.numThreads = 1;
const options = { positiveSpeechThreshold: 0.3, negativeSpeechThreshold: 0.25,
  preSpeechPadMs: 800, redemptionMs: 1400, minSpeechMs: 400, submitUserSpeechOnPause: false };
const flags = events => [events.includes('SPEECH_START'), events.includes('SPEECH_REAL_START'),
  events.includes('SPEECH_END') || events.includes('VAD_MISFIRE')].map(Number);

const wav = readFileSync(wavPath);
if (wav.toString('ascii', 0, 4) !== 'RIFF' || wav.toString('ascii', 8, 12) !== 'WAVE' ||
    wav.readUInt32LE(4) + 8 !== wav.length) throw new Error('Expected a complete RIFF WAVE file');
let pcm, format;
for (let offset = 12; offset + 8 <= wav.length;) {
  const name = wav.toString('ascii', offset, offset + 4);
  const length = wav.readUInt32LE(offset + 4);
  const start = offset + 8;
  if (start + length > wav.length) throw new Error('Truncated WAV chunk');
  if (name === 'fmt ') {
    if (length < 16) throw new Error('Invalid fmt chunk');
    format = [wav.readUInt16LE(start), wav.readUInt16LE(start + 2), wav.readUInt32LE(start + 4),
      wav.readUInt16LE(start + 12), wav.readUInt16LE(start + 14)];
  }
  if (name === 'data') {
    if (pcm) throw new Error('Multiple data chunks');
    pcm = wav.subarray(start, start + length);
  }
  offset = start + length + (length % 2);
}
if (String(format) !== '1,1,16000,2,16' || !pcm?.length || pcm.length % 2 || pcm.length > 16000 * 2 * 180)
  throw new Error('Use a nonempty PCM16 mono 16k WAV, at most 3 minutes; no automatic resampling');
const output = resolve(outputDirectory);
mkdirSync(output, { recursive: true });

let probability = 0;
const detector = new FrameProcessor(async () => ({ isSpeech: probability }), () => {}, options, 32);
detector.resume();
const boundaryRows = ['reset,probability,start,confirm,end'];
const sequences = [
  [...Array(20).fill(0), ...Array(12).fill(0.3), ...Array(43).fill(0)],
  [0.9, ...Array(42).fill(0.1), ...Array(15).fill(0.25), 0.249],
  [...Array(11).fill(0.8), ...Array(42).fill(0), 0.3, ...Array(43).fill(0)],
  [0.9, ...Array(43).fill(0), ...Array(12).fill(0.9), ...Array(43).fill(0)],
  [...Array(11).fill(0.9)], [...Array(12).fill(0.9), ...Array(43).fill(0)],
];
for (const sequence of sequences) {
  detector.reset();
  for (let i = 0; i < sequence.length; i++) {
    probability = sequence[i];
    const events = [];
    await detector.process(new Float32Array(512), event => events.push(event.msg));
    boundaryRows.push([Number(i === 0), probability, ...flags(events)].join(','));
  }
}
writeFileSync(join(output, 'boundary.csv'), boundaryRows.join('\n') + '\n');

const model = readFileSync(require.resolve('@ricky0123/vad-web/dist/silero_vad_v5.onnx'));
writeFileSync(join(output, 'model.sha256'), createHash('sha256').update(model).digest('hex') + '\n');
writeFileSync(join(output, 'input.pcm'), pcm);
const silero = await Silero.new(ort, async () => model);
const inferenceRows = ['frame,probability,start,confirm,end'];
const inference = new FrameProcessor(async frame => {
  const probs = await silero.process(frame);
  probability = probs.isSpeech;
  return probs;
}, silero.reset_state, options, 32);
inference.resume();
try {
  for (let offset = 0; offset + 1024 <= pcm.length; offset += 1024) {
    const samples = Float32Array.from({ length: 512 }, (_, i) => pcm.readInt16LE(offset + i * 2) / 32768);
    const events = [];
    await inference.process(samples, event => events.push(event.msg));
    inferenceRows.push([offset / 1024, probability, ...flags(events)].join(','));
  }
} finally {
  await silero.release();
}
writeFileSync(join(output, 'inference.csv'), inferenceRows.join('\n') + '\n');
console.log(`Exported ${boundaryRows.length - 1} boundary frames and ${inferenceRows.length - 1} inference frames. No audio was uploaded.`);
