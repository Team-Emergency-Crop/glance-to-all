import assert from "node:assert/strict";
import { test } from "node:test";
import { createCaptureSchedule } from "../capture-schedule.js";

test("first frame waits for exposure, then a burst of 3 and follow-ups at 1 s then 3 s", () => {
  const s = createCaptureSchedule();
  s.start(0);
  assert.equal(s.needsBrightness(), true);
  assert.equal(s.due(0, 20), false); // still dark after opening
  assert.equal(s.due(10, 60), true);
  s.observe(100, "UNCERTAIN");
  assert.equal(s.needsBrightness(), false);
  assert.equal(s.due(250, null), false);
  assert.equal(s.due(300, null), true); // burst gap 200 ms after the result
  s.observe(400, "UNCERTAIN");
  assert.equal(s.due(600, null), true);
  s.observe(700, "UNCERTAIN"); // burst done
  assert.equal(s.due(1600, null), false);
  assert.equal(s.due(1700, null), true); // first follow-up after 1 s
  s.observe(1800, "UNCERTAIN");
  assert.equal(s.due(4700, null), false);
  assert.equal(s.due(4800, null), true); // then every 3 s
  s.observe(4900, "UNKNOWN");
  assert.equal(s.due(7900, null), true);
});

test("two NO_ARTWORK in a row stop the aim; another outcome in between resets the count", () => {
  const s = createCaptureSchedule();
  s.start(0);
  s.observe(0, "NO_ARTWORK");
  s.observe(300, "UNKNOWN");
  s.observe(600, "NO_ARTWORK");
  assert.equal(s.stopped, false);
  s.observe(1700, "NO_ARTWORK");
  assert.equal(s.stopped, true);
  assert.equal(s.due(99999, 255), false);
  s.start(100000); // a new aim starts over
  assert.equal(s.stopped, false);
  assert.equal(s.due(100000, 255), true);
});

test("the same artwork recognized twice switches to the confirmed interval", () => {
  const s = createCaptureSchedule({ burst: 1, followIntervalsMs: [1000], confirmedIntervalMs: 5000 });
  s.start(0);
  s.observe(0, "RECOGNIZED", "a");
  assert.equal(s.due(1000, null), true);
  s.observe(1000, "RECOGNIZED", "a");
  assert.equal(s.due(2000, null), false);
  assert.equal(s.due(6000, null), true);
  s.observe(6000, "RECOGNIZED", "b"); // a different artwork goes back to the short interval
  assert.equal(s.due(7000, null), true);
  s.observe(7000, "UNKNOWN"); // UNKNOWN does not break the streak of b
  s.observe(8000, "RECOGNIZED", "b");
  assert.equal(s.due(9000, null), false);
});

test("rejects bad options", () => {
  assert.throws(() => createCaptureSchedule({ burst: 0 }), /Counts/);
  assert.throws(() => createCaptureSchedule({ followIntervalsMs: [] }), /followIntervalsMs/);
  assert.throws(() => createCaptureSchedule({ brightMin: 300 }), /brightMin/);
});
