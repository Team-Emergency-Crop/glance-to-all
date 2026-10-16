# Web VAD 연결 위치

우선 검토 후보: @ricky0123/vad-web (React 채택 시 vad-react wrapper).
실기기 비교 후 설치하고 onSpeechStart→즉시 재생 중단/서버 취소,
onSpeechEnd→발화 음성 전달, onVADMisfire→빈 턴 정리를 연결합니다.
최초 사용자 시작 동작, HTTPS/WSS, 모델·WASM·worklet 배포 경로를 확인합니다.
현재 라이브러리는 설치하지 않았습니다.
