import { access, copyFile, mkdir } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 실행 위치 대신 이 스크립트 위치를 기준으로 apps/web 경로 계산
const webRoot = fileURLToPath(new URL("../", import.meta.url));
const destination = join(webRoot, "public", "vad");

// vad-web 0.0.31의 V5 + onnxruntime-web 1.22.0의 WASM 실행용 자산
// 파일명은 라이브러리가 요청하는 이름 그대로 유지
const assets = [
  ["@ricky0123/vad-web", "silero_vad_v5.onnx"],
  ["@ricky0123/vad-web", "vad.worklet.bundle.min.js"],
  ["onnxruntime-web", "ort-wasm-simd-threaded.mjs"],
  ["onnxruntime-web", "ort-wasm-simd-threaded.wasm"],
].map(([packageName, filename]) => ({
  source: join(webRoot, "node_modules", packageName, "dist", filename),
  filename,
}));

try {
  // 원본이 모두 있는지 먼저 확인. 네트워크 다운로드는 하지 않음
  await Promise.all(assets.map(({ source }) => access(source)));
  await mkdir(destination, { recursive: true });

  // 같은 이름의 파일은 덮어쓰기. 다른 파일은 삭제하지 않음
  for (const { source, filename } of assets) {
    await copyFile(source, join(destination, filename));
    console.log(`복사: ${filename}`);
  }

  console.log(`VAD 자산 ${assets.length}개 준비 완료: public/vad/`);
} catch (error) {
  console.error("VAD 자산 준비 실패:", error instanceof Error ? error.message : error);
  if (error?.code === "ENOENT") {
    console.error("프로젝트 루트에서 npm --prefix apps/web ci로 의존성을 설치한 뒤 다시 실행하세요.");
  }
  process.exitCode = 1;
}
