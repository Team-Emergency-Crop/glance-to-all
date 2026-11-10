import assert from "node:assert/strict";
import { test } from "node:test";
import { setImmediate } from "node:timers/promises";
import { PlaybackQueue } from "../src/playback/queue.ts";
import { AudioReceiver, RECEIVER_LIMITS } from "../src/playback/receiver.ts";
import { createMockClips, runMockScenario } from "../src/playback/mock.ts";

const ref = (turnId = "turn-1", artworkContextVersion = 1, sessionId = "session-1") => ({
  sessionId, turnId, artworkContextVersion,
});
const phrase = (index, turn = ref(), audio = new Blob(["WAV fixture"], { type: "audio/wav" })) => ({
  ref: turn, index, label: `${index}.wav`, audio,
});

async function scenario(run, options = {}) {
  const players = [];
  const revoked = [];
  const changes = [];
  const clock = { time: 0, pauseCost: 0 };
  class FakeAudio extends EventTarget {
    paused = true;
    src = "";
    request = Promise.withResolvers();
    constructor() { super(); players.push(this); }
    play() { this.request = Promise.withResolvers(); return this.request.promise; }
    pause() { this.paused = true; clock.time += clock.pauseCost; }
    load() {}
    removeAttribute(name) { if (name === "src") this.src = ""; }
    start() { this.paused = false; this.dispatchEvent(new Event("playing")); this.request.resolve(); }
    finish() { this.paused = true; this.dispatchEvent(new Event("ended")); }
  }
  const original = Object.getOwnPropertyDescriptor(globalThis, "Audio");
  const create = URL.createObjectURL;
  const revoke = URL.revokeObjectURL;
  let serial = 0;
  Object.defineProperty(globalThis, "Audio", { configurable: true, value: FakeAudio });
  URL.createObjectURL = () => `blob:receiver-${serial++}`;
  URL.revokeObjectURL = url => revoked.push(url);
  let receiver;
  const queue = new PlaybackQueue({
    onChange: snapshot => receiver?.observePlaybackState(snapshot),
    onEvent: (type, item) => receiver?.observePlaybackEvent(type, item),
  });
  receiver = new AudioReceiver(queue, {
    now: () => clock.time,
    onChange: snapshot => changes.push(snapshot.state),
    ...options,
  });
  try {
    receiver.connect("session-1");
    receiver.activate(ref());
    await run({ receiver, queue, players, revoked, changes, clock });
  } finally {
    receiver.dispose();
    queue.dispose();
    await setImmediate();
    if (original) Object.defineProperty(globalThis, "Audio", original);
    else delete globalThis.Audio;
    URL.createObjectURL = create;
    URL.revokeObjectURL = revoke;
  }
}

test("output EOF waits for playback, and an empty queue before EOF is not completion", async () => {
  await scenario(async ({ receiver, players }) => {
    receiver.receive(phrase(0));
    receiver.play();
    players[0].start();
    players[0].finish();
    assert.equal(receiver.snapshot.state, "receiving");
    receiver.receive(phrase(1));
    assert.equal(players.length, 1);
    assert.equal(receiver.finish(ref(), 2), true);
    assert.equal(receiver.snapshot.state, "draining");
    players[0].start();
    players[0].finish();
    assert.equal(receiver.snapshot.state, "completed");
    assert.equal(receiver.snapshot.completedCount, 2);
    assert.equal(receiver.snapshot.heldBytes, 0);
  });
});

test("autoplay blocking keeps the receiving turn and timings until saved audio is retried", async () => {
  await scenario(async ({ receiver, queue, players, clock }) => {
    receiver.receive(phrase(0));
    receiver.play();
    players[0].request.reject(new DOMException("blocked", "NotAllowedError"));
    await setImmediate();
    assert.equal(queue.snapshot.state, "blocked");
    receiver.receive(phrase(1));
    receiver.finish(ref(), 2);
    assert.equal(receiver.snapshot.state, "draining");
    assert.equal(receiver.snapshot.receivedCount, 2);
    assert.equal(receiver.snapshot.completedCount, 0);
    assert.equal(receiver.snapshot.timings[0].startedAt, null);
    clock.time = 1200;
    queue.retry();
    players[0].start();
    assert.equal(receiver.snapshot.timings[0].startedAt, 1200);
    players[0].finish();
    players[0].start();
    players[0].finish();
    assert.equal(receiver.snapshot.state, "completed");
    assert.equal(receiver.snapshot.completedCount, 2);
    assert.equal(receiver.snapshot.heldBytes, 0);
  });
});

test("incoming audio cannot activate a turn and duplicate or skipped indices do not advance it", async () => {
  await scenario(async ({ receiver, players }) => {
    for (const wrong of [ref("old"), ref("turn-1", 2), ref("turn-1", 1, "old-session")]) {
      assert.deepEqual(receiver.receive(phrase(0, wrong)), { accepted: false, reason: "stale_turn" });
    }
    assert.deepEqual(receiver.receive(phrase(1)), { accepted: false, reason: "out_of_order" });
    assert.deepEqual(receiver.receive(phrase(0)), { accepted: true });
    assert.deepEqual(receiver.receive(phrase(0)), { accepted: false, reason: "duplicate" });
    receiver.play();
    players[0].start();
    players[0].finish();
    assert.deepEqual(receiver.receive(phrase(0)), { accepted: false, reason: "duplicate" });
    assert.equal(receiver.snapshot.receivedCount, 1);
    assert.equal(players.length, 1);
  });
});

test("cancellation discards current/pending audio, late WAV, EOF and old playback failure", async () => {
  await scenario(async ({ receiver, queue, players, revoked }) => {
    receiver.receive(phrase(0));
    receiver.receive(phrase(1));
    receiver.play();
    assert.equal(receiver.cancel(ref()), true);
    assert.equal(players[0].paused, true);
    assert.deepEqual(queue.snapshot.pending, []);
    assert.equal(receiver.snapshot.heldBytes, 0);
    assert.deepEqual(receiver.receive(phrase(2)), { accepted: false, reason: "closed_turn" });
    assert.equal(receiver.finish(ref(), 3), false);
    assert.equal(receiver.activate(ref()), false);
    players[0].request.reject(new DOMException("old play", "AbortError"));
    players[0].finish();
    await setImmediate();
    assert.equal(receiver.snapshot.state, "cancelled");
    assert.equal(players.length, 1);
    assert.equal(revoked.length, 1);
  });
});

test("a late cancellation or WAV for an old turn cannot stop its replacement", async () => {
  await scenario(async ({ receiver, queue, players }) => {
    receiver.receive(phrase(0));
    receiver.play();
    players[0].start();
    const next = ref("turn-2");
    receiver.activate(next);
    receiver.receive(phrase(0, next));
    receiver.play();
    players[0].start();
    assert.equal(receiver.cancel(ref()), false);
    assert.deepEqual(receiver.receive(phrase(1)), { accepted: false, reason: "stale_turn" });
    assert.equal(players[0].paused, false);
    assert.equal(queue.snapshot.state, "playing");
    assert.equal(receiver.snapshot.ref.turnId, "turn-2");
    receiver.finish(next, 1);
    players[0].finish();
    assert.equal(receiver.snapshot.state, "completed");
  });
});

test("context changes invalidate audio even before a new turn, including A to B to A", async () => {
  await scenario(async ({ receiver, queue, players }) => {
    receiver.receive(phrase(0));
    receiver.play();
    receiver.setContext(2);
    assert.equal(receiver.snapshot.state, "cancelled");
    assert.equal(queue.snapshot.current, null);
    assert.equal(receiver.receive(phrase(1)).reason, "stale_turn");
    receiver.activate(ref("turn-2", 2));
    receiver.setContext(3);
    const returned = ref("turn-3", 3);
    receiver.activate(returned);
    receiver.receive(phrase(0, returned));
    receiver.play();
    assert.equal(receiver.activate(ref()), false);
    assert.equal(receiver.cancel(ref()), false);
    assert.equal(receiver.receive(phrase(1)).reason, "stale_turn");
    assert.equal(players.length, 1);
    assert.equal(receiver.snapshot.ref.artworkContextVersion, 3);
  });
});

test("new session rejects old-session audio and resets the context counter", async () => {
  await scenario(async ({ receiver, queue }) => {
    receiver.receive(phrase(0));
    receiver.play();
    receiver.connect("session-2");
    assert.equal(queue.snapshot.current, null);
    const next = ref("turn-new", 1, "session-2");
    receiver.activate(next);
    assert.equal(receiver.receive(phrase(0)).reason, "stale_turn");
    assert.equal(receiver.receive(phrase(0, next)).accepted, true);
    receiver.disconnect();
    assert.equal(receiver.receive(phrase(1, next)).reason, "no_turn");
    assert.equal(receiver.activate(next), false);
  });
});

test("speech_start stops locally before the Core connection callback and measures only local handling", async () => {
  let env;
  const notices = [];
  await scenario(async current => {
    env = current;
    const { receiver, players, clock } = env;
    receiver.receive(phrase(0));
    receiver.receive(phrase(1));
    receiver.play();
    players[0].start();
    clock.pauseCost = 4;
    const notice = receiver.speechStart("utterance-2");
    assert.equal(notice.interruptedTurn.turnId, "turn-1");
    assert.equal(receiver.snapshot.stopHandlingMs, 4);
    assert.equal(receiver.receive(phrase(2)).reason, "closed_turn");
    assert.equal(notices.length, 1);
  }, {
    onSpeechStart: notice => {
      assert.equal(env.players[0].paused, true);
      assert.equal(env.queue.snapshot.current, null);
      assert.deepEqual(env.queue.snapshot.pending, []);
      notices.push(notice);
    },
  });
});

test("monotonic timings separate queue wait, play preparation and gaps", async () => {
  await scenario(async ({ receiver, players, clock }) => {
    clock.time = 10;
    receiver.receive(phrase(0));
    clock.time = 20;
    receiver.receive(phrase(1));
    clock.time = 40;
    receiver.play();
    clock.time = 70;
    players[0].start();
    receiver.finish(ref(), 2);
    clock.time = 100;
    players[0].finish();
    clock.time = 125;
    players[0].start();
    clock.time = 200;
    players[0].finish();
    const [first, second] = receiver.snapshot.timings;
    assert.equal(first.receivedToStartMs, 60);
    assert.equal(first.playRequestToStartMs, 30);
    assert.equal(first.gapMs, null);
    assert.equal(second.receivedToStartMs, 105);
    assert.equal(second.playRequestToStartMs, 25);
    assert.equal(second.gapMs, 25);
    assert.equal(receiver.snapshot.state, "completed");
  });
});

test("empty, wrong-format and oversized audio cannot consume a sequence number", async () => {
  await scenario(async ({ receiver }) => {
    class OversizedBlob extends Blob { get size() { return RECEIVER_LIMITS.maxPhraseBytes + 1; } }
    for (const audio of [new Blob(), new Blob(["pcm"], { type: "audio/l16" }), new OversizedBlob(["large"], { type: "audio/wav" })]) {
      assert.equal(receiver.receive(phrase(0, ref(), audio)).reason, "invalid_audio");
    }
    assert.equal(receiver.receive(phrase(-1)).reason, "out_of_order");
    assert.equal(receiver.receive(phrase(0)).accepted, true);
    assert.equal(receiver.snapshot.receivedCount, 1);
  });
});

test("held audio has count and byte limits, and capacity is released after playback", async () => {
  await scenario(async ({ receiver, players }) => {
    for (let index = 0; index < RECEIVER_LIMITS.maxItems; index++) assert.equal(receiver.receive(phrase(index)).accepted, true);
    assert.equal(receiver.receive(phrase(RECEIVER_LIMITS.maxItems)).reason, "capacity");
    receiver.play();
    players[0].start();
    players[0].finish();
    assert.equal(receiver.receive(phrase(RECEIVER_LIMITS.maxItems)).accepted, true);
    receiver.activate(ref("turn-2"));
    class LargeBlob extends Blob { get size() { return 10 * 1024 * 1024; } }
    const large = new LargeBlob(["large"], { type: "audio/wav" });
    for (let index = 0; index < 3; index++) assert.equal(receiver.receive(phrase(index, ref("turn-2"), large)).accepted, true);
    assert.equal(receiver.receive(phrase(3, ref("turn-2"), large)).reason, "capacity");
  });
});

test("missing phrases at EOF fail the turn instead of claiming successful playback", async () => {
  await scenario(async ({ receiver, queue }) => {
    receiver.receive(phrase(0));
    receiver.play();
    assert.equal(receiver.finish(ref(), 2), false);
    assert.equal(receiver.snapshot.state, "error");
    assert.match(receiver.snapshot.error, /구절 수/);
    assert.equal(queue.snapshot.current, null);
    assert.equal(receiver.snapshot.completedCount, 0);
    assert.equal(receiver.receive(phrase(1)).reason, "closed_turn");
  });
});

test("a playback failure closes the receiving turn and allows an explicit new turn", async () => {
  await scenario(async ({ receiver, players }) => {
    receiver.receive(phrase(0));
    receiver.receive(phrase(1));
    receiver.play();
    players[0].dispatchEvent(new Event("error"));
    assert.equal(receiver.snapshot.state, "error");
    assert.equal(receiver.snapshot.heldBytes, 0);
    assert.equal(receiver.receive(phrase(2)).reason, "closed_turn");
    receiver.activate(ref("turn-2"));
    receiver.receive(phrase(0, ref("turn-2")));
    receiver.play();
    players[0].start();
    assert.equal(receiver.snapshot.state, "receiving");
  });
});

test("completed timing history is bounded without forgetting duplicate sequence numbers", async () => {
  await scenario(async ({ receiver, players }) => {
    for (let index = 0; index < 60; index++) {
      receiver.receive(phrase(index));
      receiver.play();
      players[0].start();
      players[0].finish();
    }
    assert.equal(receiver.snapshot.timings.length, RECEIVER_LIMITS.historySize);
    assert.equal(receiver.snapshot.timings[0].index, 10);
    assert.equal(receiver.receive(phrase(0)).reason, "duplicate");
    receiver.finish(ref(), 60);
    assert.equal(receiver.snapshot.state, "completed");
  });
});

test("caller mutation and snapshots cannot change the active turn or its measurements", async () => {
  await scenario(async ({ receiver, players }) => {
    const supplied = ref("turn-2");
    receiver.activate(supplied);
    supplied.turnId = "changed";
    receiver.receive(phrase(0, ref("turn-2")));
    const snapshot = receiver.snapshot;
    snapshot.ref.turnId = "changed-again";
    snapshot.timings[0].receivedAt = -100;
    receiver.play();
    players[0].start();
    assert.equal(receiver.snapshot.ref.turnId, "turn-2");
    assert.equal(receiver.snapshot.timings[0].receivedAt, 0);
  });
});

test("normal empty output completes, and disposal blocks all late playback", async () => {
  await scenario(async ({ receiver, players, changes }) => {
    receiver.finish(ref(), 0);
    assert.equal(receiver.snapshot.state, "completed");
    assert.equal(players.length, 0);
    receiver.activate(ref("turn-2"));
    receiver.receive(phrase(0, ref("turn-2")));
    receiver.play();
    receiver.dispose();
    const count = changes.length;
    players[0].finish();
    receiver.receive(phrase(1, ref("turn-2")));
    assert.equal(changes.length, count);
    assert.equal(players[0].paused, true);
    assert.throws(() => receiver.connect("another"));
  });
});

for (const kind of ["replace", "context"]) {
  test(`speech_start before the first ${kind} transition cannot restart Mock playback`, async () => {
    await scenario(async ({ receiver, queue, players }) => {
      const messages = [];
      const source = runMockScenario(receiver, kind, createMockClips(),
        new AbortController().signal, message => messages.push(message));
      players[0].start();
      receiver.speechStart("utterance-interrupt");
      assert.equal(queue.snapshot.current, null);
      await source;
      assert.equal(receiver.snapshot.state, "cancelled");
      assert.equal(receiver.snapshot.ref.turnId, "mock-turn-1");
      assert.equal(players.length, 1);
      assert.equal(queue.snapshot.current, null);
      assert.deepEqual(queue.snapshot.pending, []);
      assert.ok(receiver.snapshot.droppedCount > 0);
      assert.ok(messages.some(message => message.includes("폐기 · closed_turn")));
    });
  });
}

test("speech_start after Mock switches to B prevents the scheduled return to A", async () => {
  await scenario(async ({ receiver, queue, players }) => {
    const switched = Promise.withResolvers();
    const source = runMockScenario(receiver, "context", createMockClips(),
      new AbortController().signal, message => {
        if (message === "mock-turn-2 · 구절 0 수신") switched.resolve();
      });
    await switched.promise;
    players[0].start();
    receiver.speechStart("utterance-at-B");
    await source;
    assert.equal(receiver.snapshot.state, "cancelled");
    assert.equal(receiver.snapshot.ref.turnId, "mock-turn-2");
    assert.equal(receiver.snapshot.ref.artworkContextVersion, 2);
    assert.equal(players.length, 1);
    assert.equal(queue.snapshot.current, null);
    assert.deepEqual(queue.snapshot.pending, []);
    assert.equal(receiver.snapshot.lastDrop, "closed_turn");
  });
});

for (const kind of ["replace", "context"]) {
  test(`uninterrupted ${kind} Mock still changes turns and completes playback`, async () => {
    await scenario(async ({ receiver, queue, players }) => {
      await runMockScenario(receiver, kind, createMockClips(), new AbortController().signal, () => {});
      assert.equal(receiver.snapshot.state, "draining");
      assert.equal(receiver.snapshot.ref.turnId, kind === "replace" ? "mock-turn-2" : "mock-turn-3");
      assert.equal(receiver.snapshot.droppedCount, 1);
      // 이전 턴은 교체 시 정리되고 현재 턴의 모든 구절만 정상 종료한다.
      while (queue.snapshot.current) {
        players.at(-1).start();
        players.at(-1).finish();
      }
      assert.equal(receiver.snapshot.state, "completed");
      assert.equal(receiver.snapshot.completedCount, kind === "replace" ? 2 : 1);
    });
  });
}
