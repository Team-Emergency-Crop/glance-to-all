# 카메라·마이크 입력 연결 위치

getUserMedia로 카메라·마이크를 얻고 프레임과 발화 음성을 Core로 전달합니다.
권한 요청은 명시적인 시작 동작에서 수행합니다. 프레임은 HTTP, 제어·음성은 WebSocket을 사용합니다.
모바일 LAN 접속은 localhost 예외가 아니므로 신뢰되는 HTTPS를 구성해야 합니다.
