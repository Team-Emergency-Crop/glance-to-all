// Float32 진폭을 16비트 signed PCM little-endian으로 변환합니다. 리샘플링은 하지 않습니다.
export function float32ToPcm16(samples: Float32Array): ArrayBuffer {
  if (samples.length === 0) throw new Error("변환할 음성 샘플이 없습니다.");

  const pcm = new ArrayBuffer(samples.length * 2);
  const view = new DataView(pcm);
  for (let index = 0; index < samples.length; index++) {
    if (!Number.isFinite(samples[index])) throw new Error("음성에 유효하지 않은 샘플이 있습니다.");
    const sample = Math.max(-1, Math.min(1, samples[index]));
    const value = Math.round(sample * (sample < 0 ? 32768 : 32767));
    view.setInt16(index * 2, value, true);
  }
  return pcm;
}

// mono PCM16 본문에 WAV 헤더를 붙입니다. sampleRate는 본문을 만든 실제 레이트입니다.
export function encodeMonoWav(pcm: ArrayBuffer, sampleRate: number): ArrayBuffer {
  if (!Number.isInteger(sampleRate) || sampleRate <= 0 || sampleRate > 0x7fffffff) {
    throw new Error("WAV 샘플레이트가 유효하지 않습니다.");
  }
  if (pcm.byteLength === 0 || pcm.byteLength % 2 !== 0 || pcm.byteLength > 0xffffffff - 36) {
    throw new Error("mono PCM16 데이터 길이가 유효하지 않습니다.");
  }

  const wav = new ArrayBuffer(44 + pcm.byteLength);
  const view = new DataView(wav);
  const writeText = (offset: number, value: string) => {
    for (let index = 0; index < value.length; index++) view.setUint8(offset + index, value.charCodeAt(index));
  };

  writeText(0, "RIFF");
  view.setUint32(4, 36 + pcm.byteLength, true);
  writeText(8, "WAVE");
  writeText(12, "fmt ");
  view.setUint32(16, 16, true); // PCM fmt 청크 길이
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true); // 초당 바이트 수
  view.setUint16(32, 2, true); // 샘플 하나의 바이트 수
  view.setUint16(34, 16, true);
  writeText(36, "data");
  view.setUint32(40, pcm.byteLength, true);
  new Uint8Array(wav, 44).set(new Uint8Array(pcm));
  return wav;
}
