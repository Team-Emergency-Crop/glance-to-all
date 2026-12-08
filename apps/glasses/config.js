// build-stt-agent.mjs writes deployment addresses; API keys stay on Core.
export const CORE_WS = "";
export const METRICS_URL = "";
export const INPUT_MODE = "aiui_stt";
export const INCLUDE_TRANSCRIPT = false;
// Local "네," for a user question: true = when the answer audio arrives (answer follows it), "tap" = at the submitting tap, false = off.
export const ACK_CUE = false;
// Sends final+interim text at the second tap instead of waiting for the final result (experimental).
export const EARLY_SUBMIT = true;
// Holds the first answer chunk up to this many ms until the next arrives, so "작- 품" plays smoothly (0 = off).
export const HOLD_FIRST_MS = 700;
// Early submit sends once the recognized text is unchanged for this many ms (lower = faster, more truncation risk).
export const STABLE_MS = 250;
// Camera frame upload (Vision). On in the released app: the camera opens only while the wearer aims (VISION_ATTENTION).
export const FRAMES_ENABLED = true;
// Core HTTP address for frames; empty derives it from CORE_WS (wss://host/ws/session -> https://host).
export const FRAME_HTTP_URL = "";
export const FRAME_INTERVAL_MS = 1000;
// true: capture only while the wearer aims (IMU), burst 3 → 1 s → 3 s, stop after 2 NO_ARTWORK. false: every FRAME_INTERVAL_MS.
export const VISION_ATTENTION = true;
// demo: artwork name top-left, subtitle bottom-right, one turn line at the bottom. debug: full status screen with buttons.
export const HUD_MODE = "demo";
