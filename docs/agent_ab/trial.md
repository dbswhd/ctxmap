# 조건부 의무화 전후 7일 관측

저장소 루트에서 Python 3.11 이상으로 실행한다. 아래 순서대로 직전 7일과 실험 7일을 비교한다.

```sh
python3 docs/agent_ab/trial.py --since 2026-12-08T03:01:00+09:00 --until 2026-12-15T03:01:00+09:00
python3 docs/agent_ab/trial.py --since 2026-12-15T03:01:00+09:00 --until 2026-12-22T03:01:00+09:00
```

기본 입력은 이 Mac의 `~/.claude/projects/*/*.jsonl`과 `~/.codex/sessions/**/*.jsonl`이다. 뒤에 파일 경로를 주면 해당 파일만 읽는다. 원문을 저장하거나 전송하지 않고 집계 JSON만 출력한다. 손상된 JSON 줄은 `invalid_lines`로 센다.

- 시작 시각 기준으로 시작점은 포함하고 종료점은 제외한다. Claude는 일반 사용자 메시지부터 마지막 응답의 `end_turn`까지, Codex는 `task_started`부터 `task_complete`까지 센다. 하위 에이전트와 미완료 턴은 제외한다. 종료 직전 시작한 작업이 끝나면 재집계한다.
- 엔진별 `all`과 세 도구가 관측되지 않은 `without`, 각 도구 사용 턴을 비교한다. 여러 도구를 쓴 턴은 각 도구에 중복 포함된다. `tokens`는 캐시 포함 입출력 합계다. Claude는 메시지 ID별 마지막 사용량, Codex는 마지막 턴 누계 또는 세션 누계 차이를 쓴다. `seconds`는 대기 포함 경과 시간이다. 각 지표의 유효 표본 수 `n`과 중앙값을 함께 본다.
- `calls`는 도구 호출 수다. 같은 턴에서 해당 도구의 첫 호출 뒤 검색(rg, grep, Grep, Glob)은 `searches`, 읽기(Read, cat, sed, head, tail)는 `raw_reads`다. 둘 중 하나라도 있으면 `fallback_proxy_turns`에 한 번 더한다. 이를 해당 도구의 `turns`로 나눠 비율을 구한다.
- 실행 래퍼는 직접 쓴 MCP 호출과 문자열 명령만 근사 인식한다. 동적 exec, 별칭, 중첩 인용은 놓치거나 코드 예시를 호출로 오인할 수 있다. 병렬 호출은 기록 순서다. 후속 탐색은 다른 대상일 수 있다. 실패·재수정과 조건 충족 여부는 이 로그만으로 판별하지 않는다. 작업 구성과 사용자의 도구 선택이 달라지므로 전후 차이를 인과 효과로 해석하지 않는다.

## 같은 대상 재조회

- `trackable_calls`와 `trackable_turns`는 대상 경로나 심볼을 추출한 호출 수와 그 호출이 있는 턴 수다. 도구별 재조회율은 `same_target_turns / trackable_turns`로 계산한다. 분모가 0이면 비율을 내지 않는다.
- 같은 완료 턴에서 **뒤에 기록된 별도 도구 요청**만 비교한다. Codex의 한 exec에 묶인 명령은 제외한다. Claude는 tool_use ID가 다르면 별도 요청으로 센다. 병렬 요청은 실제 결과를 보고 실행했는지 알 수 없다.
- 파일은 세션 작업 폴더, workdir, cd를 적용해 경로를 정규화한다. 같은 이름의 다른 파일이나 검색 디렉터리 아래 파일을 자동으로 연결하지 않는다. 변수와 와일드카드, 파일을 특정할 수 없는 파이프는 분모에서 빠질 수 있다. 심볼은 동일한 focus 대상 또는 검색식 안의 독립된 심볼 이름으로 매칭한다. 동명 심볼이나 복합 정규식은 오차가 생길 수 있다.
- `same_raw_or_search_turns`는 같은 대상의 원문 조회와 검색 합집합이다. `same_raw_read_turns`, `same_search_turns`, `same_read_turns`, `same_inspect_turns`, `same_focus_turns`는 후속 도구별 턴 수이며 서로 겹친다. `same_lines_turns`는 read의 --lines 사용이다. 한 턴 안에서 같은 지표는 한 번만 센다.
- `focus.relations_calls`와 `relations_turns`는 CLI에서 --relations를 명시한 경우만 센다. MCP를 포함한 전체 focus 수는 calls와 turns에 남는다.
- exec_command, eval(load(...)), 저장한 문자열, 일부 셸 스크립트를 정적으로 읽는다. 기록된 코드를 실행하지 않는다. 도움말과 단순 예시는 제외한다. 루프는 명령 구문 한 번으로 세며 분기 실행 여부, 동적으로 만든 명령 및 파일 변경 전후는 확정할 수 없다. 재조회는 부분 원문 확인, 수정 후 검증도 포함하므로 실패나 낭비로 단정하지 않는다.

## 12월 19일 경로 추적 보완

Codex 실행 래퍼에서 단일 실행의 고정 workdir, 명령 앞의 고정 cd와 저장한 문자열 치환을 추적한다. 인용되지 않은 `cd ~/`는 이 컴퓨터의 홈에서 시작한다. 단순한 `for f in ...; do ctxmap read "$f"; done`은 명령 하나로 세되 리터럴 목록과 제한된 중괄호 확장의 모든 대상을 연결한다. 실제 실행 여부나 순서는 보장하지 않는다. 와일드카드와 변수 목록을 현재 파일 목록으로 추측하지 않는다.

`opportunity.py --worktree-map OLD CHECKOUT`은 원본 파일이 없을 때만 명시적으로 확인한 이전 작업 폴더와 현재 저장소 경로를 연결해 **길이**를 측정한다. 명시 경로가 기본 Orca 대체 규칙에 우선하며 반복 지정할 수 있다. `--no-fallback`과 함께 쓰지 않는다. 다른 시점의 길이를 사용하므로 기본 결과와 따로 보고한다. 첫 넓은 읽기에서 사용한 명시적 대체는 `wide_mapped_turns`에, 이를 포함한 전체 대체는 `wide_fallback_turns`에 집계한다. 같은 파일 선행 판정은 원래 기록된 경로를 유지한다.

`read_without_long_raw_turns`는 긴 직접 읽기가 확인되지 않은 read 사용 턴이다. 길이 미상이 있는 경우 `read_without_long_unknown_length_turns`, 그 외 직접 읽기가 있는 경우 `read_without_long_other_raw_turns`, 직접 읽기가 감지되지 않은 경우 `read_without_any_raw_turns`로 나눈다. 마지막 항목에도 검색과 미인식 명령이 포함될 수 있다.
