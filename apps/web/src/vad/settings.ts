export const VAD_MODEL = "v5";
export const VAD_SAMPLE_RATE = 16000;
export const VAD_FRAME_SAMPLES = 512;
export const MAX_UTTERANCE_MS = 15000;

export const VAD_TUNING = {
  positiveSpeechThreshold: 0.3, // 높이면 작은 목소리를 놓칠 수 있음
  negativeSpeechThreshold: 0.25, // 높이면 말끝이 일찍 잘릴 수 있음
  redemptionMs: 1400, // 늘리면 중간 쉼을 허용하지만 종료 판단도 늦어짐
  preSpeechPadMs: 800, // 늘리면 첫 음절과 앞쪽 잡음을 함께 포함
  minSpeechMs: 400, // 높이면 짧은 오탐과 짧은 대답을 함께 버릴 수 있음
};

// STT 미리 시작 지점(오디오 실험실은 측정 로그만, 관람 화면은 Core가 early_stt를 알린 후보 발화에서 candidate_draft 전송)
export const EARLY_STT_PAUSE_MS = 500; // 이만큼 침묵하면 그때까지의 음성으로 STT를 미리 시작했다고 본다(프레임 올림 → 512ms)
export const EARLY_STT_MAX_DRAFTS = 1; // 발화당 미리 보내는 최대 횟수. 다시 말해 버려지는 STT 호출의 상한
