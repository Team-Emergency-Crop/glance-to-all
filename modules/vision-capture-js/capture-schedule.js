// When to send a frame during one aim, given the last recognition results. Pure logic (no camera, no network).
// Glasses send on demand: the camera opens on AIMING, so the first frames matter most. The burst/follow pattern
// is the one measured with AIUI Probe 6.x (2026-12-01): first result 0.4–0.55 s with the camera already open,
// 1.25–1.8 s from a cold open. The NO_ARTWORK stop and confirmed interval follow Web frame-picker.ts.

export const DEFAULT_SCHEDULE_OPTIONS = Object.freeze({
  /** Frames sent back to back after the first usable frame. */
  burst: 3,
  /** Pause between burst frames (after the previous result). (ms) */
  burstGapMs: 200,
  /** Intervals after the burst; the last value repeats. (ms) */
  followIntervalsMs: Object.freeze([1000, 3000]),
  /** Interval once the same artwork was RECOGNIZED confirmAfter times in a row. (ms) */
  confirmedIntervalMs: 3000,
  confirmAfter: 2,
  /** Stop sending for this aim after this many NO_ARTWORK in a row. */
  stopAfterNoArtwork: 2,
  /** A first frame darker than this (0–255 mean luma) is skipped while the camera adjusts exposure. */
  brightMin: 50,
});

function validate(o) {
  if (!(o.burst >= 1) || !(o.confirmAfter >= 1) || !(o.stopAfterNoArtwork >= 1)) throw new Error("Counts must be >= 1");
  if (!(o.burstGapMs >= 0) || !(o.confirmedIntervalMs > 0)) throw new Error("Intervals must be valid");
  if (!Array.isArray(o.followIntervalsMs) || o.followIntervalsMs.length === 0 || !o.followIntervalsMs.every(ms => ms > 0)) {
    throw new Error("followIntervalsMs must be a non-empty list of positive numbers");
  }
  if (!(o.brightMin >= 0 && o.brightMin <= 255)) throw new Error("brightMin must be 0–255");
}

export function createCaptureSchedule(overrides = {}) {
  const options = { ...DEFAULT_SCHEDULE_OPTIONS, ...overrides };
  validate(options);
  let sent = 0, nextAt = 0, followIdx = 0, sameArtwork = null, sameCount = 0, noArtwork = 0, stopped = false;

  function interval() {
    if (sameCount >= options.confirmAfter) return options.confirmedIntervalMs;
    return options.followIntervalsMs[Math.min(followIdx, options.followIntervalsMs.length - 1)];
  }

  return {
    get options() { return options; },
    get stopped() { return stopped; },
    get sent() { return sent; },
    /** Starts a new aim: burst again and forget the previous results. */
    start(now) {
      sent = 0; nextAt = now; followIdx = 0; sameArtwork = null; sameCount = 0; noArtwork = 0; stopped = false;
    },
    /** True when the next frame should be sent. Only the first frame of an aim is gated by brightness. */
    due(now, brightness) {
      if (stopped || now < nextAt) return false;
      return sent > 0 || brightness >= options.brightMin;
    },
    /** Whether `due` needs a brightness value (lets the caller skip measuring it). */
    needsBrightness() { return sent === 0; },
    /** Records the result of one sent frame; outcome is RECOGNIZED/UNCERTAIN/UNKNOWN/NO_ARTWORK/ERROR. */
    observe(now, outcome, artworkId = null) {
      sent++;
      if (outcome === "NO_ARTWORK") {
        noArtwork++; sameArtwork = null; sameCount = 0;
        if (noArtwork >= options.stopAfterNoArtwork) stopped = true;
      } else {
        noArtwork = 0;
        if (outcome === "RECOGNIZED" && artworkId) {
          if (artworkId === sameArtwork) sameCount++;
          else { sameArtwork = artworkId; sameCount = 1; }
        }
      }
      if (sent < options.burst) { nextAt = now + options.burstGapMs; return; }
      if (sent > options.burst) followIdx++;
      nextAt = now + interval();
    },
  };
}
