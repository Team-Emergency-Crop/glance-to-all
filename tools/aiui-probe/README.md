# AIUI 오디오 Probe 도구

실제 Core와 연결하는 안경 앱의 패키징·성능 수집은 [apps/glasses 안내](../../apps/glasses/README.md)를 따른다.
`build-stt-agent.mjs`로 앱을 묶고, `collect-turn-metrics.mjs`로 종료 기록을 저장하며,
`turn-metrics.mjs`로 p50/p95·성공률·선택적 CER/WER를 계산한다. 아래는 기존 audio probe 로그 분석 절차다.

안경 실기기 실험(GTA Audio Probe 1)의 결과를 읽는 도구다. Probe 페이지와 흉내 서버는 아직 저장소에 없고 노션 "AIUI 오디오 Probe 실기기 확인 요청" 페이지의 키트로 전달한다.

## 결과 분석

흉내 서버(`probe-server/server.mjs`)가 남긴 `probe-log.jsonl`을 넣는다. 페이지를 열 때마다 실행 하나로 나누며, 기본은 마지막 실행이다.

```sh
node tools/aiui-probe/analyze-log.mjs <probe-log.jsonl>            # 보고서(Markdown)
node tools/aiui-probe/analyze-log.mjs <probe-log.jsonl> --run 1    # 특정 실행
node tools/aiui-probe/analyze-log.mjs <probe-log.jsonl> --json     # 원자료 + 판정
```

보고서는 **반드시 고칠 것 / 결정할 것 / 문제없음**으로 나뉜다. 판정 기준은 노션 "구현 방식" 7절 위험 표와 실험 페이지 7절을 따른다. 예: `onInterruptionBegin`이 없으면 입력 모듈 수정, 재생 중 녹음이 전부 0이면 탭 방식 확정. 소리 품질(속도·음높이·틱 소리)은 로그에 없으므로 실험 페이지 4절 체크표와 함께 본다. 녹음 PCM은 Audacity Raw(Signed 16-bit, Little-endian, 1채널, 16000 Hz)로 연다.

`tests/fixtures/rehearsal-probe-log.jsonl`은 PC 리허설(가짜 AIUI 런타임 + 흉내 서버) 로그다. 가짜 런타임에는 `onInterruptionBegin`·`onstatechange`가 없어 두 항목이 "반드시 고칠 것"으로 나온다. 실기기 녹음·로그 원본은 커밋하지 않는다.

```sh
node --test tools/aiui-probe/tests/*.test.js
```
