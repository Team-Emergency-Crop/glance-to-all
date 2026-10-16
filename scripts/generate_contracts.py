"""Run with tools/contracts' environment; generated files are checked in."""
from pathlib import Path

from grpc_tools import protoc

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "contracts/proto"
OUTPUT = ROOT / "contracts/python/src"


if __name__ == "__main__":
    status = protoc.main([
        "grpc_tools.protoc",
        f"-I{SOURCE}",
        f"--python_out={OUTPUT}",
        f"--grpc_python_out={OUTPUT}",
        *[str(path.relative_to(SOURCE)) for path in sorted(SOURCE.rglob("*.proto"))],
    ])
    if status:
        raise SystemExit(status)
    print("Protobuf 메시지·gRPC 코드 생성 완료")
