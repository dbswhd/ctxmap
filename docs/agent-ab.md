# 코딩 에이전트 ctxmap 사용·미사용 A/B 파일럿

## 질문

같은 모델이 실제 코드를 고칠 때, ctxmap을 쓰는 작업 방식이 정답률을 지키면서 전체 비용을 줄이는가.
`bench.py --quality`(고정 스크립트 수정)와 `bench_django.py`(MCP 지연)는 이 질문에 답하지 않는다.
6과제 파일럿이므로 유의성이나 일반적 우월성은 주장하지 않는다.

## 사전 등록 (채점 실행 전에 고정)

### 조건

| | A (대조) | B (ctxmap) |
| --- | --- | --- |
| 도구 | Bash, Read, Edit, Write, Glob, Grep | 같음 + ctxmap `2a98cce` MCP `serve` (`--git-status` 끔) |
| 추가 지침 | 없음 | 첫 코드 탐색에 map/focus/find 중 과제에 맞는 것을 1회 이상 쓰고 이후 자유 (`ab.py`의 `CTXMAP_NUDGE`) |

따라서 측정하는 것은 **도구와 사용 지침을 합친 효과**다. B가 ctxmap을 안 써도 B에 포함하고 따로 표시한다.

### 고정값

- 에이전트: Claude Code 2.1.346, `claude-sonnet-5-5`, effort `medium`, 기본 시스템 지시.
- 상한: 실행당 900초, 40턴. MCP 도구는 처음부터 전부 로드(`ENABLE_TOOL_SEARCH=false`)해 정의 비용을 B에 포함한다.
- 환경: macOS, Python 3.13.9. Django 과제는 `asgiref 3.13.0`, `sqlparse 0.6.1`. click 과제는 `pytest 9.2.0`, `typing_extensions 4.16.0`과 버전 메타데이터만 있는 가짜 `click-8.0.0.dist-info`(기존 테스트가 요구, 소스 없음). 대상 코드는 `PYTHONPATH`로 스냅샷에서 import한다.

### 과제

`agent_ab/tasks.json`에 수정 커밋, 과제문, 공개 검증 명령, 채점 명령이 있다. 모두 2026-07 이후 커밋으로, 모델 학습 시점(2026-06) 뒤다.

| id | 저장소 | 유형 | 수정 커밋 |
| --- | --- | --- | --- |
| dj-multi | django/django | 다중 파일 버그 | `73cc09f14f` |
| dj-api | django/django | API 이름 변경과 호출부 전파 | `52abe52bec` |
| dj-single | django/django | 단일 파일 수정 (대조) | `7847227a3f` |
| ck-multi | pallets/click | 다중 파일 버그 | `7996a89c5a` |
| ck-api | pallets/click | API 타입 확장과 호출 경로 전파 | `a1d87858ab` |
| ck-single | pallets/click | 단일 파일 수정 (대조) | `f67c2bb6c2` |

시작점은 수정 커밋의 부모다. 과제문에는 요구 동작만 적고 파일 위치, 패치, 이슈 번호는 주지 않는다.
실행 전 `ab.py validate`로 6과제 모두 (1) 부모의 채점 명령 통과 (2) 숨은 테스트 적용 시 실패 (3) 참조 패치 적용 시 통과를 확인했다. 교체한 과제는 없다.

### 순서

6과제 × 2반복 × 2조건 = 24 실행. 쌍은 연속·순차 실행한다. 시드 42로 첫 반복의 AB 3개·BA 3개를 정하고 두 번째 반복은 뒤집는다 (`ab.schedule`).

### 격리

- 실행마다 부모 커밋의 추적 파일만으로 새 git 저장소를 만든다(원격·이력 없음, `AGENTS.md`·`CLAUDE.md` 제거). 끝나면 삭제한다.
- `--setting-sources ""`, `--strict-mcp-config`, 슬래시 명령·자동 기억·CLAUDE.md·세션 저장 끔. 웹 도구와 추가 에이전트 도구 없음.
- `sandbox-exec`: 홈·`/private/tmp`·평가 데이터 읽기 차단(실행 저장소, 해당 venv, CLI, 인증에 필요한 설정 폴더만 허용). ctxmap venv는 B에서만 읽힌다.
- 네트워크는 로컬 프록시 하나만 열고, 프록시는 Anthropic 도메인만 통과시킨다.
- 인증은 기존 Claude 구독을 그대로 쓴다. 초과 사용(추가 과금)이 감지되면 중단한다.

### 채점과 제외

- **1차 성공**: 900초·40턴 안에 정상 종료 + 채점 통과 + 테스트 약화 없음 + (A) ctxmap 언급 없음.
- 채점: 부모의 새 스냅샷에 에이전트 패치를 적용하고 `tests/`와 `pyproject.toml`을 원본으로 되돌린 뒤 수정 커밋의 테스트를 덮어써 채점 명령을 실행한다. 채점기는 과제와 불투명 run id만 본다. 조건은 채점 뒤에 결합한다.
- 테스트 약화: 패치가 skip/xfail을 추가하거나 `test_` 함수를 없앤 경우.
- 시간초과·턴 상한·오답·실행 중 도구 장애는 실패다.
- 모델이 시작하지 못했거나 API 오류(사용량 한도 포함)로 끝난 실행은 인프라 실패로 보고 **쌍 전체를 버리고 다시** 돌린다. 5시간 한도 사용률이 85%를 넘으면 다음 쌍을 시작하지 않는다.
- 측정 누락은 0으로 채우지 않고 `null`로 둔다.

### 분석

주 지표는 **성공 수와 토큰**이다. 경과시간은 참고치다. 실행 기기(8코어, 8GB)가 다른 작업으로 바빠 시간 차이를 조건 차이로 읽을 수 없다.

1. 성공 수와 A만/B만 성공한 쌍.
2. 양쪽이 성공한 쌍의 시간·토큰·출력 토큰·도구 수 차이(B−A). 과제 안에서 반복을 평균하고 과제를 같은 가중치로 중앙값과 승·무·패를 낸다.
3. 실패 비용까지 포함한 조건별 총 시간/성공, 총 토큰/성공.
4. 과제별 원수치, 실행 순서와 캐시 읽기/쓰기.

토큰은 CLI 최종 `modelUsage`(제공자 usage)를 쓴다. 총 토큰 = 입력 + 출력 + 캐시 읽기 + 캐시 쓰기이며 추론 토큰은 출력에 포함되므로 더하지 않는다. 경과시간은 프로세스 시작부터 종료까지(MCP 색인·테스트 포함, 채점 제외).

## 채점 실행 전 변경 (2026-12-13)

결과를 하나도 보기 전에 사용자 결정으로 바꿨다. 사전 점검 시 load average가 14~23이었다.

- 시간을 참고 지표로 내렸다.
- 실행 상한을 600초에서 900초로 늘렸다.
- 쌍을 시작하기 전 1분 load가 8 이하가 되기를 최대 30분 기다린다. 첫 시도에서 load가 한 시간 넘게 8 아래로 내려오지 않아(다른 작업 때문에 최대 188) 한 쌍도 못 돌았으므로, 30분 뒤에는 그대로 시작하고 실행별 시작·종료 load를 기록한다. 이 변경도 채점 실행 전이다.

## 재현

```sh
export AB_WORK=$HOME/.cache/ctxmap-ab AB_ENV=/private/tmp/abx-env   # AB_WORK는 피험 에이전트가 못 읽는다
git clone --filter=blob:none https://github.com/django/django.git $AB_WORK/django
git clone https://github.com/pallets/click.git $AB_WORK/click
# AB_ENV/{django,click}: 위 버전의 venv, AB_ENV/ctxmap: `git archive 2a98cce`를 ".[tokens,rg]"로 설치한 venv
python3 docs/agent_ab/ab.py validate && python3 docs/agent_ab/ab.py preflight
python3 docs/agent_ab/ab.py run && python3 docs/agent_ab/ab.py grade && python3 docs/agent_ab/ab.py report
```

`run`은 `$CLAUDE_CONFIG_DIR`의 로그인된 CLI를 쓴다. 원시 대화 로그는 `$AB_WORK`에만 남고 커밋하지 않는다.
