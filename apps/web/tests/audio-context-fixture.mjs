import { setImmediate } from "node:timers/promises";

export const flushAudio = async () => { await setImmediate(); await setImmediate(); };
export const deferred = () => Promise.withResolvers();

/** 오디오 시계와 JS 알림을 따로 움직여 예약 재생·늦은 콜백을 검증한다. */
export function installAudioContext() {
  const originals = new Map(["AudioContext", "requestAnimationFrame", "cancelAnimationFrame"]
    .map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  const originalNow = Object.getOwnPropertyDescriptor(performance, "now");
  const contexts = [];
  const frames = new Map();
  let serial = 0;
  const control = { now: 0, resumeError: null, resumeGate: null, suspendError: null, suspendGate: null, decodeError: null, decodeGate: null,
    startError: null, duration: 1, channels: 1, rate: 24000, stopCost: 0 };
  class Context {
    currentTime = 0;
    state = "suspended";
    destination = {};
    onstatechange = null;
    sources = [];
    resumeCalls = 0;
    decodeCalls = 0;
    closeCalls = 0;
    constructor(options) { this.sampleRate = options.sampleRate; contexts.push(this); }
    resume() {
      this.resumeCalls++;
      if (control.resumeError) return Promise.reject(control.resumeError);
      if (control.resumeGate) return control.resumeGate.promise.then(() => this.setState("running"));
      this.setState("running");
      return Promise.resolve();
    }
    suspend() {
      if (control.suspendError) return Promise.reject(control.suspendError);
      if (control.suspendGate) return control.suspendGate.promise.then(() => this.setState("suspended"));
      this.setState("suspended");
      return Promise.resolve();
    }
    setState(state) { this.state = state; this.onstatechange?.(); }
    async close() { this.closeCalls++; this.setState("closed"); }
    async decodeAudioData() {
      this.decodeCalls++;
      const { duration, channels, rate, decodeError, decodeGate } = control;
      if (decodeGate) await decodeGate.promise;
      if (decodeError) throw decodeError;
      return { duration, length: duration * rate, numberOfChannels: channels, sampleRate: rate };
    }
    createBufferSource() {
      const source = {
        buffer: null, onended: null, when: null, stopped: false, disconnected: false, ended: false,
        connect() {},
        start(when) { if (control.startError) throw control.startError; this.when = when; },
        stop() { this.stopped = true; control.now += control.stopCost; },
        disconnect() { this.disconnected = true; },
      };
      this.sources.push(source);
      return source;
    }
  }
  Object.defineProperty(globalThis, "AudioContext", { configurable: true, value: Context });
  Object.defineProperty(globalThis, "requestAnimationFrame", { configurable: true, value: callback => {
    const id = ++serial; frames.set(id, callback); return id;
  } });
  Object.defineProperty(globalThis, "cancelAnimationFrame", { configurable: true, value: id => frames.delete(id) });
  Object.defineProperty(performance, "now", { configurable: true, value: () => control.now });
  const frame = () => {
    const pending = [...frames.values()]; frames.clear();
    for (const callback of pending) callback(control.now);
  };
  const advance = async (seconds, { notify = true, wall = true } = {}) => {
    const context = contexts.at(-1);
    if (wall) control.now += (seconds - context.currentTime) * 1000;
    context.currentTime = seconds;
    if (notify) {
      for (const source of context.sources) {
        if (!source.stopped && !source.ended && source.when !== null && seconds >= source.when + source.buffer.duration) {
          source.ended = true;
          source.onended?.();
        }
      }
      frame();
    }
    await flushAudio();
  };
  return { contexts, control, frames, advance, frame,
    restore() {
      for (const [key, descriptor] of originals) {
        if (descriptor) Object.defineProperty(globalThis, key, descriptor); else delete globalThis[key];
      }
      if (originalNow) Object.defineProperty(performance, "now", originalNow); else delete performance.now;
    },
  };
}
