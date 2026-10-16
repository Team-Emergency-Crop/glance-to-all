"""Install only the minimum runtime and contract-generation dependencies."""
import shutil
import sys

from _common import ROOT, run, uv_binary


def main() -> None:
    uv = uv_binary()
    npm = shutil.which("npm")
    if not npm:
        raise SystemExit("Node.js/npm이 필요합니다. .node-version을 확인하세요.")
    for project in ["tools/contracts", "apps/core", "apps/vision"]:
        lock_exists = (ROOT / project / "uv.lock").exists()
        command = [uv, "sync", "--directory", str(ROOT / project)]
        if lock_exists:
            command.append("--locked")
        run(command)
        if project == "tools/contracts":
            run([uv, "run", "--directory", str(ROOT / project), "--locked", "python", str(ROOT / "scripts/generate_contracts.py")])
    web = ROOT / "apps/web"
    run([npm, "ci" if (web / "package-lock.json").exists() else "install"], cwd=web)
    print("최소 환경 준비 완료. python3 scripts/dev.py 로 실행하세요.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
