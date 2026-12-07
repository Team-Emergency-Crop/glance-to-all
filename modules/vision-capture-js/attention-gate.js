// Attention state machine ported from apps/web/src/capture/attention.ts (same rules and defaults).
// It decides "is the wearer still looking the same way", not "is the head perfectly still".
// Units: acceleration m/s², rotation rad/s, time ms. No runtime APIs; the caller feeds sensor samples.

// Same values as Web (tuned 2026-11-16, docs/vision-s1-attention.md) and used unchanged in the
// Rokid AIUI Probe 6.x runs (2026-12-01), where the wearer reported the aim/look/walk behaviour as acceptable.
export const DEFAULT_ATTENTION_OPTIONS = Object.freeze({
  walkWindowMs: 1000,
  walkEnterStd: 0.7,
  walkExitStd: 0.4,
  walkEnterHoldMs: 300,
  walkExitHoldMs: 400,
  aimWindowMs: 1000,
  aimWindowWalkingMs: 1200,
  aimEnterDeg: 3,
  aimExitDeg: 6,
});

const RAD_TO_DEG = 180 / Math.PI;
// A longer gap between samples means the previous judgement can no longer be trusted.
const MAX_GAP_MS = 1000;

function validate(options) {
  if (!(options.walkWindowMs > 0) || !(options.aimWindowMs > 0) || !(options.aimWindowWalkingMs > 0)) {
    throw new Error("Attention windows must be positive");
  }
  if (!(options.walkExitStd >= 0) || !(options.walkEnterStd > options.walkExitStd)) {
    throw new Error("walkEnterStd must be greater than walkExitStd");
  }
  if (!(options.aimEnterDeg > 0) || !(options.aimExitDeg >= options.aimEnterDeg)) {
    throw new Error("aimExitDeg must be at least aimEnterDeg");
  }
  if (!(options.walkEnterHoldMs >= 0) || !(options.walkExitHoldMs >= 0)) throw new Error("Hold times must be >= 0");
}

/**
 * Rokid Glasses Gyroscope axes for the gate: beta = x (pitch), gamma = y (yaw).
 * The optical axis (z, head roll) is left out because it does not move the picture centre.
 * Verified on the device with AIUI Probe 3–6 (2026-11-28 ~ 12-01).
 */
export function glassesRotation(gyro) {
  if (!gyro || !Number.isFinite(gyro.x) || !Number.isFinite(gyro.y)) return null;
  return { beta: gyro.x, gamma: gyro.y };
}

/** Returns {state, aimDeg, walkStd, aimingMs}; state is "WALKING" | "SCANNING" | "AIMING". */
export function createAttentionGate(overrides = {}) {
  let options = { ...DEFAULT_ATTENTION_OPTIONS, ...overrides };
  validate(options);
  let accel = [], rotation = [], walking = false, walkOverSince = null, walkUnderSince = null;
  let state = "SCANNING", aimSince = null, lastTime = -Infinity, aimDeg = Number.NaN, walkStd = 0;

  function reset() {
    accel = []; rotation = []; walking = false; walkOverSince = walkUnderSince = null;
    state = "SCANNING"; aimSince = null; lastTime = -Infinity; aimDeg = Number.NaN; walkStd = 0;
  }
  function snapshot(now = lastTime) {
    return { state, aimDeg, walkStd, aimingMs: aimSince === null ? null : Math.max(0, now - aimSince) };
  }
  // Keep the newest sample outside the window so the window is fully covered.
  function trim(samples, oldest) {
    while (samples.length > 1 && samples[1].t <= oldest) samples.shift();
  }
  function updateWalking(now) {
    if (accel.length < 2) { walkStd = 0; return; }
    let sum = 0;
    for (const sample of accel) sum += sample.magnitude;
    const mean = sum / accel.length;
    let variance = 0;
    for (const sample of accel) variance += (sample.magnitude - mean) ** 2;
    walkStd = Math.sqrt(variance / accel.length);
    if (!walking) {
      walkOverSince = walkStd > options.walkEnterStd ? (walkOverSince ?? now) : null;
      if (walkOverSince !== null && now - walkOverSince >= options.walkEnterHoldMs) { walking = true; walkOverSince = null; }
    } else {
      walkUnderSince = walkStd < options.walkExitStd ? (walkUnderSince ?? now) : null;
      if (walkUnderSince !== null && now - walkUnderSince >= options.walkExitHoldMs) { walking = false; walkUnderSince = null; }
    }
  }
  /** Net turn angle (deg) in the window: rotation integrated as a vector, so tremor cancels out. */
  function netAngleDeg(windowMs, now) {
    const start = now - windowMs;
    if (rotation.length < 2 || rotation[0].t > start) return Number.NaN; // window not filled yet
    let beta = 0, gamma = 0;
    for (let i = 1; i < rotation.length; i++) {
      const dt = (rotation[i].t - Math.max(rotation[i - 1].t, start)) / 1000;
      if (dt <= 0) continue;
      beta += rotation[i].beta * dt;
      gamma += rotation[i].gamma * dt;
    }
    return Math.hypot(beta, gamma) * RAD_TO_DEG;
  }
  function updateAiming(now, previous) {
    const windowMs = walking ? options.aimWindowWalkingMs : options.aimWindowMs;
    aimDeg = netAngleDeg(windowMs, now);
    if (state === "AIMING") {
      // Starting to walk does not end aiming; only the window angle does.
      if (Number.isFinite(aimDeg) && aimDeg > options.aimExitDeg) { state = walking ? "WALKING" : "SCANNING"; aimSince = null; }
      return;
    }
    if (Number.isFinite(aimDeg) && aimDeg <= options.aimEnterDeg) {
      state = "AIMING";
      aimSince = Math.max(now - windowMs, Number.isFinite(previous) ? -Infinity : now); // aiming began with the window
      return;
    }
    state = walking ? "WALKING" : "SCANNING";
    aimSince = null;
  }

  return {
    get options() { return options; },
    get state() { return state; },
    configure(next) { const merged = { ...options, ...next }; validate(merged); options = merged; },
    reset,
    snapshot,
    /** Feeds one sample {accel:{x,y,z}|null, rotation:{beta,gamma}|null}; stale or repeated times are ignored. */
    push(timeMs, sample) {
      if (!Number.isFinite(timeMs)) throw new Error("Sample time is not finite");
      if (timeMs <= lastTime) return snapshot(timeMs);
      if (timeMs - lastTime > MAX_GAP_MS) reset();
      const previous = lastTime;
      lastTime = timeMs;
      const a = sample?.accel, r = sample?.rotation;
      if (a && [a.x, a.y, a.z].every(Number.isFinite)) accel.push({ t: timeMs, magnitude: Math.hypot(a.x, a.y, a.z) });
      if (r && Number.isFinite(r.beta) && Number.isFinite(r.gamma)) rotation.push({ t: timeMs, beta: r.beta, gamma: r.gamma });
      trim(accel, timeMs - options.walkWindowMs);
      trim(rotation, timeMs - Math.max(options.aimWindowMs, options.aimWindowWalkingMs));
      updateWalking(timeMs);
      updateAiming(timeMs, previous);
      return snapshot(timeMs);
    },
  };
}
