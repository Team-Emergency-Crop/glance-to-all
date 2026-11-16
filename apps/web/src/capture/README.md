# 카메라·마이크 입력 연결 위치

getUserMedia로 카메라·마이크를 얻고 프레임과 발화 음성을 Core로 전달합니다.
권한 요청은 명시적인 시작 동작에서 수행합니다. 프레임은 HTTP, 제어·음성은 WebSocket을 사용합니다.
모바일 LAN 접속은 localhost 예외가 아니므로 신뢰되는 HTTPS를 구성해야 합니다.

## 주시 판정과 프레임 선정 (visit-lab)

폰이 완전히 멈춘 순간이 아니라 **같은 방향을 계속 보고 있는 동안** 프레임을 보냅니다. 경로는 그대로
client → Core(`POST /api/sessions/{id}/frames`) → Vision(gRPC) → Core → client 입니다.

| 모듈 | 역할 | 입력 → 출력 |
| --- | --- | --- |
| `attention.ts` `AttentionGate` | 가속도 크기의 1초 표준편차로 걷기(WALKING), 1.0초(걸을 때 1.2초) 창의 순 이동 각도로 조준(AIMING)을 판정. 진입 3° / 해제 6°, 걷기 진입 0.7 / 해제 0.4 m/s² (2026-11-16 실측으로 조정, [측정 기록](../../../../docs/vision-s1-attention.md)) | 센서 샘플 → 상태·`aimDeg`·`walkStd` |
| `motion.ts` `MotionGate` | 순간 회전 속도 RMS. 전송 시점은 정하지 않고 프레임 점수의 번짐 계수로만 씀 | 회전 속도 → RMS |
| `frame-picker.ts` `FramePicker` | AIMING 동안 창(300ms → 1000ms → 같은 작품 2회 뒤 3000ms)의 마지막 1초에서 최고 점수 1장(점수 20 미만 제외). NO_ARTWORK 2회 연속이면 이번 조준은 전송 중지. 조준이 끊긴 뒤 2초 안에 다시 조준하면 이어감 | 점수 → 보낼 프레임 |
| `frame-uploader.ts` | 업로드와 `Server-Timing` 파싱(`core`, `vision`, `v_decode`…`v_total`) | JPEG → 결과·시간 |
| `frame-timing-history.ts` / `-panel.ts` | 프레임별 시간을 localStorage에 저장하고 CSV로 내보냄 | 결과 → CSV 행 |
| `sensor-log.ts` / `-panel.ts` | 센서 원시값·판정·라벨(걷기/둘러보기/주시/지나가며 보기)을 메모리에 기록하고 CSV로 내보냄. 임계값 보정용 | 샘플 → CSV |

프레임 CSV 열: `score`(고른 프레임 점수) · `resumed`(이어간 창이면 1). 시간 열(ms): `aim_hold_ms`(조준 시작→전송) · `select_ms`(창 시작→선정) · `frame_age_ms`(촬영→전송 시작) · `encode_ms` ·
`upload_ms`(폰 시계) · `core_ms`(Core 수신→응답) · `core_vision_ms`(Core↔Vision gRPC 왕복) · `vision_*_ms`(Vision 단계) ·
`e2e_ms`(= frame_age + encode + upload). 구간 비용은 뺄셈으로 구합니다: 폰↔Core 네트워크 = upload − core,
Core 내부 = core − core_vision, Core↔Vision 전송 = core_vision − vision_total.

센서 권한이 없으면 자동 전송은 하지 않고 수동 전송만 됩니다.
