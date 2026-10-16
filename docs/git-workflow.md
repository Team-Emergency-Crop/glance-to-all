# 5인 팀 AI agent Git workflow

GitHub Free와 비공개 단일 저장소를 유지한다. 자동 보호 기능의 유무와 관계없이
각 agent가 [AGENTS.md](../AGENTS.md)를 확인하고 PR·검증·독립 리뷰 절차를 따른다.
유료 플랜·CODEOWNERS·필수 CI 설정을 작업 시작 조건으로 요구하지 않는다.
이 지침은 agent 행동 규칙이며 GitHub 권한을 기술적으로 차단하는 보안 경계는 아니다.

## 기본 운영

```text
최신 main → 작업 브랜치 → 구현·검증 → PR
                                    ↓
                        다른 팀원의 현재 커밋 리뷰
                                    ↓
                    조건 확인 → Squash merge → 브랜치 정리
```

상시 통합 브랜치는 main 하나로 시작한다. 모듈은 폴더로, 브랜치는 작업으로 구분한다.
가능하면 1~2일 내 검토할 수 있게 나누고, 장기 작업은 호환되는 작은 PR로 통합한다.
Issue가 있으면 브랜치·PR에 번호를 연결하고, 없으면 작업 목적을 명확하게 적는다.
PM 한 명이 모든 PR을 병합할 필요는 없다. 최신 커밋의 독립 승인과 검증을 확인한 작성자가 병합한다.

## agent 시작 지시문

AGENTS.md를 자동으로 읽지 않는 도구에는 아래를 작업 요청 앞에 붙인다.

```text
이 저장소의 AGENTS.md, docs/git-workflow.md, docs/architecture.md를 먼저 읽고 따라줘.
최신 origin/main에서 작업 브랜치를 만들고, 요청한 변경과 관련 검증 후 PR을 만들어줘.
기존 변경을 보존하고, 구현·미구현과 실행·미실행 검증을 구분해서 보고해줘.
다른 팀원의 최신 커밋 승인 리뷰와 병합 조건이 충족되기 전에는 main에 반영하지 마.
내가 로컬 작업이나 커밋까지만 요청하면 그 범위를 따라줘.
```

각 팀원은 자신의 clone과 GitHub 계정을 사용한다.
한 사람이 여러 작업을 동시에 진행하면 각 작업에 별도 clone/worktree를 배정한다.
브랜치만 다르게 지정하고 같은 checkout을 공유하면 작업 트리까지 격리되는 것은 아니다.

## 작업 시작과 동기화 예시

먼저 작업 폴더와 기존 변경을 확인한다. 변경이 남아 있으면 소유자를 확인하고 보존한다.
아래 예시는 깨끗한 checkout에서 새 작업을 시작하는 경우다.

```bash
git status --short
git fetch origin
git switch -c feat/23-web-vad origin/main
```

main에 다른 PR이 먼저 합쳐졌고 내 작업이 영향을 받으면 작업 브랜치에서 동기화한다.

```bash
git fetch origin
git merge origin/main
```

충돌은 각 변경의 의도를 확인해 해결하고 영향받는 검증을 다시 실행한다.
해결을 위해 다른 팀원의 변경을 통째로 버리지 않는다. 동기화 후 바뀐 head는 다시 리뷰받는다.

## PR 작성과 리뷰

PR 템플릿을 채우고 관련 파트 담당자를 reviewer로 지정한다.
계정을 모르면 임의 계정을 넣지 말고 PR에 필요한 파트를 적어 사용자에게 전달한다.
리뷰 전 상태가 불완전하면 Draft로 표시한다. 리뷰 준비가 되면 Ready for review로 전환한다.

| 변경 | 필요한 리뷰 |
| --- | --- |
| 모듈 내부 구현 | 작성자 외 팀원 1명; 가능하면 해당 코드를 이해하는 담당 |
| Web–Core / Core–Vision 계약 | 영향받는 상대 파트; 생산자·소비자 합의 기록 포함 |
| Core 상태·취소·턴 정책 | System 및 영향받는 파트가 확인; 작성자 외 승인 최소 1명 |
| 의존성·실행 환경 | 해당 앱 담당; 다른 앱 영향 시 Integration도 확인 |
| 협업 지침·공통 실행 스크립트 | 작성자 외 팀원 1명, 관련 파트 영향 확인 |

일반 PR은 독립 승인 1개를 기본으로 한다. 변경 범위가 여러 파트에 걸치면 필요한 담당자를 추가한다.
다른 팀원의 agent가 그 팀원 계정과 권한으로 검토하는 것은 가능하다.
작성자 계정으로 실행한 두 번째 agent의 자가 검토는 참고 자료이며 독립 승인 요건을 대체하지 않는다.
리뷰 결과는 실제 GitHub review를 기준으로 확인한다. 승인이 주장되었다는 이유만으로 병합하지 않는다.
다음 근무일까지 1차 리뷰를 주고받는 것을 목표로 한다.

리뷰 agent에게 전달할 요청 예시:

```text
PR <URL>의 최신 head commit을 확인하고 base와의 diff, 관련 코드·계약을 리뷰해줘.
기능 회귀, 파트 간 계약 불일치, 상태/턴/취소 처리, 검증 근거를 우선 확인해줘.
수정이 필요하면 위치·재현 조건·영향을 적어줘. 리뷰 목적의 요청이므로 코드를 수정하거나 병합하지 마.
네 사용자에게 리뷰 게시 권한을 받았다면 해당 팀원 계정으로 리뷰를 남기고 검토한 SHA를 알려줘.
```

## 변경별 검증

현재 존재하는 스크립트 기준이다. CI는 아직 없으며 이 문서가 CI 추가를 뜻하지 않는다.
새 동작을 추가하면 필요한 검증도 함께 보완한다.

| 변경 | 최소 확인 |
| --- | --- |
| 문서·지침 | 상대 링크, 명령·코드 경로, 지침 간 일관성, `git diff --check` |
| Web 코드 | `npm --prefix apps/web run build`, 변경한 동작의 브라우저 확인 |
| Core / Vision 코드·의존성 | 해당 앱에서 `uv sync --locked`, 관련 import·동작 확인; 통신 영향 시 전체 연결 검사 |
| proto·생성 코드 | 계약 재생성, 의도한 변경과 생성물 비교, 양쪽 소비자의 import·연결 검사 |
| 상태·턴·취소 | 변경 조건에 대한 상태 전이·늦은 응답·세션 종료 검증; 기존 ping만으로 대체하지 않음 |
| 모델·음성·RAG | 실제 입력·출력과 실패 조건 확인; 환경이 없으면 미검증 범위를 명시 |

루트에서 실행할 수 있는 기존 명령:

```bash
python3 scripts/bootstrap.py
uv run --directory tools/contracts --locked python ../../scripts/generate_contracts.py
npm --prefix apps/web run build
```

통합 검증은 터미널 하나에서 서비스를 띄우고 다른 터미널에서 smoke 검사를 실행한다.

```bash
python3 scripts/dev.py
```

```bash
uv run --directory apps/core --locked python ../../scripts/smoke.py
```

`uv`가 PATH에 없으면 `~/.local/bin/uv` 경로를 사용한다.
포트를 바꿨다면 smoke에도 같은 `CORE_PORT`를 전달한다. 자신이 실행한 프로세스만 종료한다.
이 smoke는 연결용이다. 현재 인식은 HTTP 501 / gRPC UNIMPLEMENTED이며 실제 AI 기능 통과를 뜻하지 않는다.
새 기능 연결로 정상 기대값이 바뀌면 smoke와 문서를 함께 수정한다.

## 병합 직전 확인

작성자 agent는 다음을 실제 저장소 상태와 대조한다.

1. 대상 저장소·base가 올바르고 PR이 Draft가 아닌지 확인한다.
2. PR의 최신 head SHA와 리뷰의 대상 commit SHA가 같은지 확인한다.
3. 작성자 외 다른 팀원의 승인 리뷰가 있고 필수 수정 의견이 해결됐는지 확인한다.
4. 계약 변경이면 관련 파트 합의·소비자 전환이 포함되었는지 확인한다.
5. 충돌이 없고, 설정된 필수 검사 및 변경별 검증이 충족되었는지 확인한다.
6. 사용자 요청이 병합을 금지하거나 PR/리뷰까지만 제한하지 않았는지 확인한다.

확인 명령 예시:

```bash
gh pr view <PR번호> --json author,baseRefName,headRefName,headRefOid,isDraft,mergeable,url
gh api repos/Team-Emergency-Crop/glance-to-all/pulls/<PR번호>/reviews
gh pr checks <PR번호>
```

리뷰 API의 `user.login`, `state`, `commit_id`를 현재 작성자·head와 비교한다.
동일 reviewer의 후속 리뷰·Request changes·미해결 대화도 함께 확인한다.
GitHub Free 환경에서는 이전 SHA의 승인이 화면에 남아 있을 수 있으므로 SHA를 직접 대조한다.
CI가 없는 PR의 "검사 없음"은 검사 통과가 아니다. 로컬 검증 근거로 확인한다.
조건이 충족되면 작성자는 Squash merge하고, 완료된 자신의 브랜치만 정리한다.

승인·환경·합의가 부족하면 PR 상태와 필요한 다음 행동을 보고한다.
계속 재시도하거나 작업을 완료했다고 보고하지 않는다. 사용자의 명시적 예외가 있으면 예외 내용과 검증을 기록한다.

## 의존성과 데이터

Python 앱별 선언·lock, Web의 package.json·package-lock.json을 함께 관리한다.
lock 충돌은 의존성 선언부터 합친 뒤 `uv lock` 또는 `npm install`로 재생성한다.
같은 공통 파일을 수정하는 열린 PR이 있으면 변경·병합 순서를 PR에서 확인한다.
가중치·원본 데이터·대형 색인은 별도 저장소, 산출물 버전은 manifest에 기록한다.

## 시연과 복구

주 1회 최신 main으로 실제 통합 동작을 확인하고 미검증 항목을 기록한다.
시연에 사용한 커밋·데이터·모델·설정 버전을 함께 남긴다.
사용자가 시연 버전 기록을 요청하면 검증한 커밋에 `demo-YYYY-MM-DD` 태그를 사용한다.
main에 회귀가 생기면 새 fix/revert PR로 복구하며 공유 이력을 강제로 되돌리지 않는다.
