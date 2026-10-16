"""Start only this repository's processes; Ctrl+C cleans up their process groups."""
import os
import shutil
import signal
import socket
import subprocess
import time

from _common import ROOT, uv_binary


def main() -> None:
    uv = uv_binary()
    npm = shutil.which("npm")
    if not npm:
        raise SystemExit("npm이 필요합니다.")
    ports = {name: int(os.getenv(name, str(default))) for name, default in [
        ("CORE_PORT", 8000), ("VISION_PORT", 50051), ("WEB_PORT", 5173)
    ]}
    if len(set(ports.values())) != 3 or any(not 0 < port < 65536 for port in ports.values()):
        raise SystemExit("세 서비스에 서로 다른 유효 포트를 지정하세요.")
    for name, port in ports.items():
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                raise SystemExit(f"{name}={port} 사용 중. 해당 환경 변수로 다른 포트를 지정하세요.")
    for project in ["apps/core", "apps/vision"]:
        if not (ROOT / project / ".venv").exists():
            raise SystemExit("python3 scripts/bootstrap.py 를 먼저 실행하세요.")
    if not (ROOT / "apps/web/node_modules").exists():
        raise SystemExit("python3 scripts/bootstrap.py 를 먼저 실행하세요.")
    environment = os.environ.copy()
    environment.update({name: str(port) for name, port in ports.items()})
    environment.update({
        "VISION_HOST": "127.0.0.1",
        "VISION_ADDRESS": f"127.0.0.1:{ports['VISION_PORT']}",
    })
    commands = [
        (ROOT, [uv, "run", "--locked", "--directory", str(ROOT / "apps/vision"), "python", "-m", "glance_vision.grpc_server"]),
        (ROOT, [uv, "run", "--locked", "--directory", str(ROOT / "apps/core"), "uvicorn", "glance_core.main:app", "--host", "127.0.0.1", "--port", str(ports["CORE_PORT"]), "--workers", "1"]),
        (ROOT / "apps/web", [npm, "run", "dev"]),
    ]
    children: list[subprocess.Popen] = []
    try:
        for cwd, command in commands:
            children.append(subprocess.Popen(command, cwd=cwd, env=environment, start_new_session=(os.name != "nt")))
        print(f"Web: http://127.0.0.1:{ports['WEB_PORT']} | Core docs: http://127.0.0.1:{ports['CORE_PORT']}/docs", flush=True)
        print("서비스가 준비되면 화면에서 연결을 확인하세요. 종료: Ctrl+C", flush=True)
        while True:
            for child in children:
                if child.poll() is not None:
                    raise SystemExit(f"하위 프로세스 종료(code={child.returncode}). 나머지 프로세스도 정리합니다.")
            time.sleep(0.3)
    except KeyboardInterrupt:
        pass
    finally:
        for child in reversed(children):
            try:
                if os.name == "nt":
                    child.terminate()
                else:
                    os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    child.kill()
                else:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    main()
