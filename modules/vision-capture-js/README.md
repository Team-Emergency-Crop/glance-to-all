# AIUI 글라스 카메라 촬영

안경 앱의 프레임 업로더가 쓰는 촬영 함수다. 업로드·세션·주시 판정은 포함하지 않는다.

```js
import { captureJpeg, closeCamera } from '../../lib/capture-jpeg.js';

const jpeg = await captureJpeg(); // ArrayBuffer (Blob.arrayBuffer()가 없으면 Uint8Array)
await fetch(url, { method: 'POST', headers: { 'Content-Type': 'image/jpeg' }, body: jpeg });

// onHide·onUnload
closeCamera();
```

`app.json`의 `permissions`에 `"CAMERA"`가 필요하다(`["RECORD_AUDIO", "INTERNET", "CAMERA"]`로 실기기 확인).
`capture-jpeg.js`는 `glasses-camera.js`를 가져오므로 두 파일을 같은 `lib` 폴더에 함께 넣는다.

## 동작

| 항목 | 값 |
| --- | --- |
| 촬영 | `getUserMedia({video: 1280×720})` → `ImageCapture.grabFrame()` 720×1280 → `createImageBlob` JPEG 품질 0.85 |
| 카메라 켜기 | 첫 호출에서 켠다. 켜기 시간 제한 5초 |
| 카메라 끄기 | 마지막 촬영 후 2초 동안 호출이 없으면 자동으로 끈다. `closeCamera()`는 즉시 끈다 |
| 어두운 첫 프레임 | 켠 직후 평균 밝기 50 미만이면 최대 3장 버리고 다시 찍는다. 그래도 어두우면 그 프레임을 돌려준다 |
| 동시 호출 | 진행 중인 촬영 결과를 함께 받는다 |
| 실패 | 카메라를 끄고 reject한다. 다음 호출에서 다시 켠다 |

카메라를 매번 새로 켜면 1.25~1.8초, 켜진 상태에서 한 장은 0.4~0.55초가 걸렸다(AIUI Probe 6.x 실측).
그래서 연속 촬영 사이에는 카메라를 켜 둔다. 호출 간격을 2초보다 길게 잡으면 매번 새로 켠다.
캔버스는 밝기 측정용 16px 하나만 재사용한다(프레임마다 만들면 몇 분 뒤 에이전트가 종료됐다, Probe 6.2).

설정을 바꾸려면 인스턴스를 직접 만든다.

```js
import { createCaptureJpeg } from '../../lib/capture-jpeg.js';
const camera = createCaptureJpeg({ options: { idleCloseMs: 3000 } });
const jpeg = await camera.captureJpeg();
camera.close();
```

## 확인

```sh
node --test modules/vision-capture-js/tests/*.test.js
```

PC 테스트는 AIUI API를 가짜로 바꿔 넣는다. `createImageBlob`의 Blob에서 바이트를 꺼내는 단계(`arrayBuffer()`)는
AIUI 문서에 있지만 실기기 확인은 따로 필요하다.
