# Web VAD 연결 위치

`microphone.ts`는 마이크 시작·종료와 입력 크기 확인을 담당합니다.
개발용 `/audio-lab.html`에서 사용하며 VAD·녹음·서버 전송은 아직 연결하지 않았습니다.
권한 응답 대기 중 종료와 탭 숨김·페이지 이탈·개발 중 모듈 교체에서도 입력을 정리합니다.
입력이 종료되거나 음소거되면 자동으로 다른 입력을 열지 않고 사용자의 재시작을 기다립니다.
브라우저 기본 입력으로 시작하므로 실제 이어폰 입력 여부는 장치명과 실기기 입력으로 확인해야 합니다.

Node.js 24.18.0에서 마이크 수명·늦은 응답·권한 거부를 가짜 장치로 검사:

```bash
node --test apps/web/tests/microphone.test.mjs
```

가짜 장치 검사는 실제 마이크·무선 이어폰·모바일 라우팅 검증을 대신하지 않습니다.

우선 검토 후보: @ricky0123/vad-web (React 채택 시 vad-react wrapper).
실기기 비교 후 설치하고 onSpeechStart→즉시 재생 중단/서버 취소,
onSpeechEnd→발화 음성 전달, onVADMisfire→빈 턴 정리를 연결합니다.
최초 사용자 시작 동작, HTTPS/WSS, 모델·WASM·worklet 배포 경로를 확인합니다.
현재 라이브러리는 설치하지 않았습니다.
