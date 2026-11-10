import assert from "node:assert/strict";
import { test } from "node:test";
import { setImmediate } from "node:timers/promises";
import { MAX_PLAYBACK_ITEMS, PlaybackQueue } from "../src/playback/queue.ts";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

const clip = (id, audio = new Blob(["WAV fixture"])) => ({ id, label: `${id}.wav`, audio });

async function scenario(run, change = () => {}) {
  const players = [];
  const created = [];
  const revoked = [];
  const events = [];
  class FakeAudio extends EventTarget {
    src = "";
    paused = true;
    ended = false;
    playCalls = 0;
    pauseCalls = 0;
    request = deferred();
    constructor() { super(); players.push(this); }
    play() { this.playCalls++; this.request = deferred(); return this.request.promise; }
    pause() { this.paused = true; this.pauseCalls++; }
    load() {}
    removeAttribute(name) { if (name === "src") this.src = ""; }
    start() {
      this.paused = false;
      this.dispatchEvent(new Event("playing"));
      this.request.resolve();
    }
    finish() {
      this.ended = true;
      this.paused = true;
      this.dispatchEvent(new Event("ended"));
    }
  }

  const originalAudio = Object.getOwnPropertyDescriptor(globalThis, "Audio");
  const create = URL.createObjectURL;
  const revoke = URL.revokeObjectURL;
  Object.defineProperty(globalThis, "Audio", { configurable: true, value: FakeAudio });
  URL.createObjectURL = () => {
    const url = `blob:test-${created.length}`;
    created.push(url);
    return url;
  };
  URL.revokeObjectURL = (url) => revoked.push(url);
  const queue = new PlaybackQueue({
    onChange: (snapshot) => change(snapshot, queue),
    onEvent: (type, item) => events.push({ type, id: item?.id }),
  });
  try {
    await run({ queue, players, events, created, revoked });
  } finally {
    queue.dispose();
    await setImmediate();
    if (originalAudio) Object.defineProperty(globalThis, "Audio", originalAudio);
    else delete globalThis.Audio;
    URL.createObjectURL = create;
    URL.revokeObjectURL = revoke;
  }
}

test("files wait for play, then advance only after normal completion in FIFO order", async () => {
  await scenario(async ({ queue, players, events, created, revoked }) => {
    queue.enqueue([clip("001"), clip("002"), clip("003")]);
    assert.equal(players.length, 0);
    assert.equal(queue.snapshot.pending.length, 3);
    queue.play();
    queue.play();
    assert.equal(players.length, 1);
    assert.equal(players[0].playCalls, 1);
    assert.equal(queue.snapshot.state, "starting");
    for (let index = 0; index < 3; index++) {
      const player = players[0];
      player.start();
      player.dispatchEvent(new Event("playing"));
      assert.equal(queue.snapshot.state, "playing");
      assert.equal(queue.snapshot.current.id, `00${index + 1}`);
      assert.equal(queue.snapshot.pending.length, 2 - index);
      const oldUrl = player.src;
      player.finish();
      assert.ok(revoked.includes(oldUrl));
    }
    assert.equal(queue.snapshot.state, "idle");
    assert.equal(queue.snapshot.current, null);
    assert.equal(queue.snapshot.completedCount, 3);
    assert.equal(players.length, 1);
    assert.deepEqual(events.map(({ type, id }) => `${type}:${id}`), [
      "started:001", "ended:001", "started:002", "ended:002", "started:003", "ended:003",
    ]);
    assert.deepEqual(revoked, created);
  });
});

test("stop pauses immediately, discards pending files, and ignores late playing/ended events", async () => {
  await scenario(async ({ queue, players, events, created, revoked }) => {
    queue.enqueue([clip("001"), clip("002")]);
    queue.play();
    const old = players[0];
    queue.stop();
    assert.equal(old.paused, true);
    assert.equal(old.pauseCalls, 1);
    assert.equal(old.src, "");
    old.start();
    old.finish();
    await setImmediate();
    queue.play();
    assert.equal(players.length, 1);
    assert.equal(queue.snapshot.state, "idle");
    assert.equal(queue.snapshot.current, null);
    assert.deepEqual(queue.snapshot.pending, []);
    assert.equal(queue.snapshot.completedCount, 0);
    assert.deepEqual(events, [{ type: "stopped", id: "001" }]);
    assert.deepEqual(revoked, created);
  });
});

test("a rejected old play request cannot clear a replacement queue", async () => {
  await scenario(async ({ queue, players, events, revoked }) => {
    queue.enqueue([clip("old"), clip("discard")]);
    queue.play();
    const oldRequest = players[0].request;
    queue.stop();
    queue.enqueue([clip("new")]);
    queue.play();
    players[0].start();
    oldRequest.reject(new DOMException("old request aborted", "AbortError"));
    await setImmediate();
    assert.equal(queue.snapshot.current.id, "new");
    assert.equal(queue.snapshot.state, "playing");
    assert.equal(events.filter(({ type }) => type === "error").length, 0);
    assert.equal(revoked.length, 1);
  });
});

test("a media error clears pending audio, releases the URL, and permits a fresh selection", async () => {
  await scenario(async ({ queue, players, events, created, revoked }) => {
    queue.enqueue([clip("broken"), clip("never-played")]);
    queue.play();
    players[0].dispatchEvent(new Event("error"));
    players[0].request.reject(new DOMException("invalid format", "NotSupportedError"));
    await setImmediate();
    assert.equal(queue.snapshot.state, "error");
    assert.match(queue.snapshot.error, /broken.wav/);
    assert.deepEqual(queue.snapshot.pending, []);
    assert.equal(events.filter(({ type }) => type === "error").length, 1);
    assert.deepEqual(revoked, created);
    queue.enqueue([clip("good")]);
    assert.equal(players.length, 1);
    queue.play();
    players[0].start();
    assert.equal(queue.snapshot.current.id, "good");
    assert.equal(queue.snapshot.state, "playing");
  });
});

test("autoplay rejection preserves audio until an explicit retry, including later arrivals", async () => {
  await scenario(async ({ queue, players, events, created, revoked }) => {
    queue.enqueue([clip("001"), clip("002")]);
    queue.play();
    players[0].request.reject(new DOMException("blocked", "NotAllowedError"));
    await setImmediate();
    assert.equal(queue.snapshot.state, "blocked");
    assert.match(queue.snapshot.error, /재생 버튼/);
    assert.equal(players.length, 1);
    assert.equal(queue.snapshot.current.id, "001");
    queue.enqueue([clip("003")]);
    queue.play();
    assert.equal(players[0].playCalls, 1);
    assert.equal(queue.snapshot.state, "blocked");
    assert.match(queue.snapshot.error, /재생 버튼/);
    assert.deepEqual(queue.snapshot.pending.map(item => item.id), ["002", "003"]);
    assert.deepEqual(events, []);
    assert.deepEqual(revoked, []);
    queue.retry();
    assert.equal(players[0].playCalls, 2);
    assert.equal(created.length, 1);
    players[0].start();
    assert.equal(queue.snapshot.state, "playing");
    players[0].finish();
    assert.equal(queue.snapshot.current.id, "002");
  });
});

test("prepare plays a valid silent WAV immediately and reuses its player for delayed audio", async () => {
  await scenario(async ({ queue, players, events, created, revoked }) => {
    queue.prepare();
    assert.equal(players[0].playCalls, 1);
    const preparation = players[0].request;
    assert.equal(queue.snapshot.state, "idle");
    assert.deepEqual(events, []);
    queue.enqueue([clip("response")]);
    queue.play();
    assert.equal(players.length, 1);
    assert.equal(players[0].playCalls, 2);
    assert.deepEqual(revoked, [created[0]]);
    preparation.reject(new DOMException("source changed", "AbortError"));
    players[0].start();
    await setImmediate();
    assert.equal(queue.snapshot.state, "playing");
    assert.deepEqual(events, [{ type: "started", id: "response" }]);
  });
});

test("stopping during preparation releases silence without emitting response events", async () => {
  await scenario(async ({ queue, players, events, created, revoked }) => {
    queue.prepare();
    queue.stop();
    players[0].request.reject(new DOMException("stopped", "AbortError"));
    await setImmediate();
    assert.equal(players[0].src, "");
    assert.deepEqual(revoked, created);
    assert.deepEqual(events, []);
  });
});

test("stopping while blocked discards the saved response and disables retry", async () => {
  await scenario(async ({ queue, players, revoked }) => {
    queue.enqueue([clip("001"), clip("002")]);
    queue.play();
    players[0].request.reject(new DOMException("blocked", "NotAllowedError"));
    await setImmediate();
    queue.stop();
    queue.retry();
    assert.equal(players[0].playCalls, 1);
    assert.equal(revoked.length, 1);
    assert.equal(queue.snapshot.state, "idle");
    assert.deepEqual(queue.snapshot.pending, []);
  });
});

test("audio appended during playback and after normal drain keeps its order", async () => {
  await scenario(async ({ queue, players, events }) => {
    queue.enqueue([clip("001")]);
    queue.play();
    players[0].start();
    queue.enqueue([clip("002")]);
    assert.equal(players.length, 1);
    players[0].finish();
    players[0].start();
    players[0].finish();
    queue.enqueue([clip("003")]);
    assert.equal(players.length, 1);
    players[0].start();
    players[0].finish();
    assert.deepEqual(events.filter(({ type }) => type === "started").map(({ id }) => id), ["001", "002", "003"]);
    queue.stop();
    queue.enqueue([clip("after-stop")]);
    assert.equal(players.length, 1);
    assert.equal(queue.snapshot.state, "idle");
  });
});

test("invalid batches are rejected without partially adding files or interrupting valid playback", async () => {
  await scenario(async ({ queue, players }) => {
    queue.enqueue([clip("001")]);
    queue.play();
    players[0].start();
    for (const batch of [
      [clip("002"), clip("001")],
      [clip("002"), clip("empty", new Blob())],
        Array.from({ length: MAX_PLAYBACK_ITEMS }, (_, index) => clip(`extra-${index}`)),
    ]) {
      assert.throws(() => queue.enqueue(batch));
      assert.equal(queue.snapshot.current.id, "001");
      assert.equal(queue.snapshot.pending.length, 0);
      assert.equal(players[0].paused, false);
    }
    const large = new Blob([new Uint8Array(17 * 1024 * 1024)]);
    assert.throws(() => queue.enqueue([clip("large-a", large), clip("large-b", large)]), /32 MiB/);
    assert.equal(queue.snapshot.pending.length, 0);
  });
});

test("stopping from a state callback before play starts prevents the request", async () => {
  await scenario(async ({ queue, players, created, revoked }) => {
    queue.enqueue([clip("001")]);
    queue.play();
    assert.equal(players[0].playCalls, 0);
    assert.equal(queue.snapshot.state, "idle");
    assert.deepEqual(revoked, created);
  }, (snapshot, queue) => {
    if (snapshot.state === "starting") queue.stop();
  });
});

test("a stop from the playing callback cannot emit a stale started event afterwards", async () => {
  await scenario(async ({ queue, players, events }) => {
    queue.enqueue([clip("001"), clip("002")]);
    queue.play();
    players[0].start();
    assert.equal(queue.snapshot.state, "idle");
    assert.equal(players[0].paused, true);
    assert.deepEqual(queue.snapshot.pending, []);
    assert.deepEqual(events, [{ type: "stopped", id: "001" }]);
  }, (snapshot, queue) => {
    if (snapshot.state === "playing") queue.stop();
  });
});

test("dispose releases active audio and rejects any further additions", async () => {
  await scenario(async ({ queue, players, created, revoked }) => {
    queue.enqueue([clip("001"), clip("002")]);
    queue.play();
    queue.dispose();
    queue.dispose();
    players[0].request.reject(new DOMException("aborted", "AbortError"));
    await setImmediate();
    assert.equal(players[0].paused, true);
    assert.deepEqual(revoked, created);
    assert.throws(() => queue.enqueue([clip("new")]), /종료/);
    queue.play();
    assert.equal(players.length, 1);
  });
});
