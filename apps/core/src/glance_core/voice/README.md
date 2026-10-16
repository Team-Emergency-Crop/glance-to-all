# Voice 담당 연결 위치

상용 STT·스트리밍 TTS Adapter를 이 모듈에 구현합니다. 별도 FastAPI 서버를 만들지 않습니다.
Web VAD의 발화 음성을 받아 STT하고, Core가 만든 문장·구절을 받아 오디오 스트림을 반환합니다.
취소·timeout·오디오 포맷·실제 재생 완료를 구분하고 API 키와 SDK는 구현 PR에서 추가합니다.
현재 음성 SDK·VAD·음성 처리 코드는 설치·구현하지 않았습니다.
