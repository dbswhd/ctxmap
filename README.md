# ctxmap

코드베이스를 **토큰 예산 안에 들어가는 컨텍스트 한 장**으로 바꿔 주는 CLI/MCP 도구다.
에이전트에게 저장소를 통째로 읽히는 대신, 지금 질문에 필요한 심볼과 그 주변만 잘라서 준다.
코드 그래프를 이름으로만 나열하는 도구가 아니라, 바로 읽고 쓸 수 있는 소스 조각을 예산에 맞춰 고른다.

1. **증분 SQLite 인덱스** (`.ctxmap/index.db`) — `git ls-files --cached --others --exclude-standard` + `mtime_ns/size` 비교로 바뀐 파일만 다시 파싱한다. `.gitignore`는 그대로 존중하면서 아직 `git add`하지 않은 새 파일도 바로 인덱싱한다.
2. **`map`** — 엔트리포인트·허브 심볼·모듈 구성·최근 커밋을 1,200토큰 안에. `git status`로 지금 수정 중인 파일(`## Working tree`)이 있으면 맨 앞에 붙고, 그 파일에 정의된 허브는 랭킹 가중치를 받는다.
3. **`focus`** — 심볼 하나(또는 파일 하나)에 대해 **실제 소스 본문 + 호출자/피호출자의 실제 코드 스니펫 + 매핑된 테스트 + git 이력**을 1,800토큰 안에.
4. **`find`** — 문자열 검색 결과를 **심볼 단위로 묶어** 소스·호출자·테스트·다운스트림까지 1,800토큰 안에.
5. **사용 기록** — `map`/`focus`/`find`가 실행될 때마다 `.ctxmap/usage.jsonl`에 출력 토큰·소요 시간을 남기고, `stats`가 명령별 횟수와 평균을 함께 보여 준다(인덱스를 재구축해도 기록은 남는다).
6. **`ui`** — 같은 색인을 브라우저에서 그래프로 보는 읽기 전용 뷰어. `mode=ro`로만 읽고 아무것도 쓰지 않는다.

파서는 tree-sitter로 Python/JS/TS를 읽고, 검색은 ripgrep이 있으면 쓰고 없으면 `git grep`, 그다음 순수 파이썬으로 내려간다.
`tiktoken`이 있으면 cl100k_base로 토큰을 세고, 없거나 오프라인이면 휴리스틱 계수로 폴백한다.

## 설치

```bash
git clone https://github.com/dbswhd/ctxmap.git
cd ctxmap
python3 -m venv .venv                  # 또는 uv venv .venv
.venv/bin/python -m pip install -e ".[tokens,dev]"
```

`tokens`는 tiktoken, `dev`는 pytest다. ripgrep 바이너리까지 venv 안에 넣고 싶으면 `-e ".[tokens,dev,rg]"`로 설치하면 `.venv/bin/rg`가 생긴다. 시스템에 `rg`가 이미 있으면 굳이 필요 없다.

요구 사항은 Python 3.11 이상이다.

## 사용법

```bash
# 저장소 지도 (기본 1,200 토큰)
ctxmap map --root /path/to/repo

# 심볼 컨텍스트 팩 (기본 1,800 토큰)
ctxmap focus handle --root /path/to/repo --budget 1800

# 문자열 검색 → 심볼 단위 팩 (rg 있으면 rg, 없으면 git grep, 그다음 python)
ctxmap find "handle" --root /path/to/repo --budget 1800
ctxmap find "(TODO|FIXME)" --root . --max-symbols 5
ctxmap find "utf-8" --root . --backend git

# 파일 단위: 심볼 아웃라인 + 핵심 심볼 본문
ctxmap focus tiny_service/app.py --root /path/to/repo

# 인덱스만 갱신하고 수치 확인
ctxmap index --root /path/to/repo [--full]
ctxmap stats --root /path/to/repo

# MCP 서버 (stdio, newline-delimited JSON-RPC 2.0)
ctxmap serve --root /path/to/repo

# 색인 그래프를 브라우저에서 (읽기 전용 뷰어)
ctxmap ui --root /path/to/repo [--port 8765] [--no-open]
```

`map`/`focus`/`find`는 **쿼리 직전에 자동으로 증분 갱신**한다. 별도 `index` 호출은 필요 없다.

| 옵션 | 의미 |
| --- | --- |
| `--root` | 저장소 루트 (기본 `.`) |
| `--budget` | 토큰 예산 (map 1200 / focus·find 1800 기본) |
| `--max-callers` / `--max-callees` | 스니펫으로 보여 줄 이웃 개수 (기본 6) |
| `--max-symbols` | `find`이 확장할 심볼 수 (기본 3) |
| `--backend` | `find` 검색 백엔드 `auto`/`rg`/`git`/`python` (기본 auto) |
| `-i` | `find` 대소문자 무시 (기본은 스마트 케이스) |
| `--full` | 인덱스 전체 재구축 |
| `--json` | 구조화 출력 (텍스트·토큰·trimmed 목록·인덱스 수치) |

환경변수 `CTXMAP_TOKENIZER=chars`를 주면 tiktoken(약 0.3초 임포트)을 건너뛰고 휴리스틱 계수(단어+구두점 ×1.05)를 쓴다. 코드 기준 평균 오차 약 7%다.
`CTXMAP_NO_LOG=1`이면 사용 기록(`.ctxmap/usage.jsonl`)을 남기지 않는다(벤치마크용).

### MCP

`initialize` / `tools/list` / `tools/call`만 구현한 경량 stdio 서버다.
노출 도구는 `ctxmap_map`(root, budget), `ctxmap_focus`(target, root, budget), `ctxmap_find`(pattern, root, budget).
Claude Desktop·Cursor 등의 stdio 설정에 `ctxmap serve --root <repo>`를 등록하면 된다.

`initialize` 응답에는 `instructions`가 함께 실린다(한 문단, 약 140토큰). 에이전트가 도구를 고르기 전에 읽는 자리라, "grep·sed 대신 ctxmap부터", 어떤 확장자를 인덱싱하는지, 나머지 언어는 직접 읽으라는 것까지 여기에 적어 둔다.

### 에이전트에 심어 두기

MCP를 붙이지 않고 CLI만 쓰는 에이전트라면 `CLAUDE.md`·`AGENTS.md`·`GEMINI.md` 같은 지침 파일에 아래 두 줄을 그대로 넣으면 된다. `.py`/`.js`/`.ts`/`.tsx`가 섞인 저장소에도 같이 통한다.

```md
`.py`/`.js`/`.ts`/`.tsx`가 섞인 저장소에서 구조를 파악하거나 일부만 읽어야 할 때는 `grep -A`·`sed -n`보다 `ctxmap map` → `ctxmap focus <심볼|파일>` → `ctxmap find <정규식>` 순서를 먼저 쓴다.
MCP 서버를 붙였다면 같은 일을 `ctxmap_map`·`ctxmap_focus`·`ctxmap_find` 도구로 하고, 호출자·테스트·다운스트림이 함께 오니 파일 전체를 읽지 않는다.
```

## `ui` — 에이전트가 받는 것을 브라우저에서

```bash
ctxmap ui --root .                         # http://127.0.0.1:8765/ 를 열고 Ctrl-C까지 돈다
ctxmap ui --root . --port 9000 --no-open   # 포트만 바꾸고 브라우저는 직접 연다
ctxmap ui --root . --host 0.0.0.0          # 같은 네트워크의 다른 기기에서 본다
```

오른쪽에는 에이전트가 받는 팩이 나온다. 아무것도 고르지 않으면 `ctxmap map` 팩(1,200토큰 예산), 노드를 고르면 그 심볼의 `ctxmap focus` 팩(모듈 노드는 그 파일의 팩)(1,800토큰)이다. 몇 토큰이 들었는지, 섹션마다 몇 토큰이고 들어갔는지 예산을 넘어 빠졌는지를 보여 주고, 들어간 섹션은 눌러서 본문을 펼친다. 같은 이름의 정의가 여럿이라 이름으로 부르면 다른 정의가 잡히는 경우에도 알려 준다.

색인을 **읽기 전용**으로만 연다. `.ctxmap/index.db`는 `mode=ro`라 뷰어를 띄워 둬도 색인 파일이 생기거나 바뀌지 않는다(팩도 색인을 다시 만들지 않고 지금 색인으로 만든다). 뷰어 프로세스의 `git` 호출은 `GIT_OPTIONAL_LOCKS=0`으로 돌려 git 인덱스를 건드리지 않는다. 읽다 실패하면 화면에 빈 상태만 남는다.

* `--root`의 레포에 더해, 같은 부모 디렉터리에서 `.ctxmap/index.db`를 가진 형제 프로젝트가 레포 목록에 오른다. 색인이 없는 루트도 "색인 없음"으로 올라오고, 고르면 `ctxmap map`을 한 번 돌리라는 안내가 뜬다.
* 왼쪽은 심볼 그래프다(캔버스, 힘 기반 배치). 노드 크기는 연결 수, 색은 파일이다(심볼이 많은 파일 8개가 제 색을 받고, 나머지는 회색, 테스트는 옅은 회색. 왼쪽 아래에 색 풀이. 선은 호출하는 쪽 파일의 색), 고리는 모듈, 테두리는 작업 중 파일이다. 노드를 누르면 호출자·피호출자·테스트만 남고 나머지는 흐려지며, 선에는 방향 화살표가 붙는다. 끌어서 옮기고, 휠로 확대, 더블클릭으로 전체 보기.
* `/`로 검색해 Enter·Shift+Enter로 일치하는 노드를 차례로 고르고, Esc로 고른 것을 푼다(오른쪽은 레포 지도 팩으로 돌아간다). 그래프에 드는 심볼은 허브와 `git status`가 짚은 작업 중 파일을 씨앗으로 최대 180개다.
* 엣지는 이름만 들고 있으므로, 같은 파일에서 못 찾으면 **같은 언어 계열**(`.py/.pyi`끼리, `.js/.jsx/.ts/.tsx`끼리) 안에서만 이름을 잇는다 — Python `dict.get()`이 JS의 `get`에 이어지지 않는다.
HTTP로는 네 개만 연다.

| 경로 | 응답 |
| --- | --- |
| `GET /` | 화면 한 장(HTML). 데이터는 아래 API에서 받는다 |
| `GET /api/repos` | 레포 목록(이름·경로·색인 유무·파일/심볼/엣지 수) |
| `GET /api/graph?repo=<이름>[&max_nodes=N]` | 노드·선·파일 목록·통계·사용량 |
| `GET /api/pack?repo=<이름>[&target=<심볼>]` | 에이전트가 받을 글(`target`이 없으면 map, 있으면 focus)·토큰·섹션별 토큰과 포함 여부 |

색인이 없거나(`reason: "missing"`) 이름이 틀리면(`reason: "unknown"`) 200과 함께 `available: false`와 빈 그래프를 준다. `ui`는 `cli`가 `ui` 서브커맨드를 실행할 때만 임포트되므로 `map`·`focus`·`find`·`serve`는 이 모듈을 아예 로드하지 않는다.

## 인덱스 스키마

```sql
files(path, mtime_ns, size, lang)
symbols(id, file, name, qualname, kind, start_line, end_line, sig)   -- kind: module|function|class|method
edges(src_id, dst_name, kind, line)                                   -- kind: calls|imports|inherits|tests
meta(key, value)                                                      -- 엔트리포인트 플래그, 카운트 캐시
```

* 파일마다 `module` 심볼을 하나 두고, 모듈 수준 호출/임포트의 `src_id`로 쓴다.
* `focus`의 호출자/피호출자는 `dst_name`을 이름으로 해석한다(스코프 해석 없음, 아래 한계 참고).

### 증분 갱신

1. `git ls-files --cached --others --exclude-standard`(추적 + 미추적, `.gitignore` 적용) → 코드 확장자만 필터.
2. 각 파일 `stat().st_mtime_ns/size`를 `files` 테이블과 비교.
3. 바뀐 파일만 재파싱·재삽입, 사라진 파일은 `symbols`/`edges`/`files` 행 삭제.
4. 테스트 엣지는 변경이 있을 때만 전역 재계산.

새로 만든 파일을 저장하기만 하면(=`git add` 전) 다음 `map`/`focus`/`find`에서 바로 보인다.
`.gitignore`·`.git/info/exclude`가 제외한 경로는 인덱스에 들어오지 않는다.

## `map`

### 작업 중인 파일 먼저

`git status --porcelain -uall`이 보고한 수정·추가·삭제·미추적 파일을 코드 파일만 골라 맨 앞 섹션으로 싣는다.
`git diff HEAD --numstat`의 증감 줄수까지 붙으므로, "지금 무엇을 하고 있었는지"가 지도의 첫 줄이다.
그 파일들에 정의된 심볼은 허브 랭킹에서 가중치(+2 파일)를 받아 `· editing` 표시와 함께 위로 올라온다.

```
## Working tree (3 code files changed · +3 −3 · 1 untracked · git status)
  M  tiny_service/store.py                    +2 −2        4 symbols
  M  tiny_service/pairs.py                    +1 −1        4 symbols
  ?? tests/test_decode.py                     untracked    1 symbol
```

예산이 빠듯해도 이 섹션은 첫 번째라 살아남는다(`map`은 `must_keep=0`이므로 뒤에서부터 잘린다).

### `tests` 엣지와 1-hop/2-hop 연결

테스트 파일(`test_*.py`, `*_test.py`, `tests/**`, `*.test.js`, `*.spec.ts` 등)에 정의된 심볼이 대상 심볼을 호출/임포트하면 `tests` 엣지로 연결한다. `focus`/`find`는 이를 `## Tests` 섹션에 실제 테스트 본문으로 보여 주며, **대상 심볼을 직접 부르는 테스트(1-hop)를 먼저** 놓고, 그 심볼을 부르는 함수를 부르는 테스트(2-hop, 한 단계 더 3-hop)를 뒤에 붙인다.
메서드는 자기 클래스를 만드는 호출자를 1-hop으로 빌려 온다 — `parse()`가 `Tree(...)`를 만드는 것이 곧 `Tree.handle_starttag`를 돌리는 일이기 때문이다.

```
## Tests (3 · 1-hop 2 · 3-hop 1)
### test_handle_stores_every_pair  tests/test_service.py:4-5
### test_handle_fills_missing_fields  tests/test_service.py:8-9
### test_run_reads_a_payload_file  tests/test_app.py:4-7  [via run]
```

짧은 예산에서는 가까운 테스트부터 남고, `[...]`의 `via`가 어느 호출자를 거쳤는지 말해 준다.

## `find` — 텍스트 검색을 심볼 단위 컨텍스트로

`rg`(ripgrep)가 PATH에 있으면 `rg --json`으로, 없으면 `git grep -n`으로, 그것도 안 되면 추적 파일을 직접 정규식으로 훑는다. 세 백엔드는 같은 `(파일, 줄)` 집합을 내도록 맞췄고 `--backend`로 고정할 수 있다.
문자열 인덱스 테이블은 만들지 않는다 — 검색은 항상 새로 하고, 인덱스는 **"이 줄을 소유한 심볼이 누구인지"**만 답한다.

| 백엔드 | 조건 | 특징 |
| --- | --- | --- |
| `rg` | PATH에 `rg` | `.gitignore` 존중, 바이너리 자동 제외, 가장 빠름 |
| `git-grep` | git 저장소 | 추적 파일만, `-I`로 바이너리 제외 |
| `python` | 그 외 | 추적 파일을 직접 스캔(4MB 초과·바이너리 제외) |

스마트 케이스: 패턴에 대문자가 없으면 대소문자 무시, 있으면 구분(`-i`로 강제 무시).

**심볼로 묶고 랭킹한다.** 매칭 줄을 포함하는 가장 안쪽 심볼(`start_line <= line <= end_line`)로 묶고,
① 프로덕션 먼저(테스트 파일은 뒤) ② **심볼 이름에 검색어가 들어 있으면 앞으로** ③ 히트 수 ④ 프로덕션 호출자 수 ⑤ 짧은 심볼 순으로 정렬한다.
②가 `section=` 검색에서 SQL 컬럼 대입을 가진 함수보다 URL을 만드는 함수를 먼저 오게 하는 장치다.

상위 `--max-symbols`(기본 3)개 심볼마다 예산 우선순위대로 싣는다.

```
소스(히트 주변 ±8줄, 30줄 이하 심볼은 전문)  >  호출자 콜사이트  >  테스트(1-hop → 2-hop)
>  2-hop 다운스트림  >  패턴을 품은 테스트 목록  >  다음 심볼
```

`## Downstream`은 상위 심볼이 부르는 함수를 2홉까지 정의만 훑고, 중간에 클래스가 나오면 그 메서드 목록(줄 번호)까지 보여 준다. 문자열을 **만드는** 코드에서 그 문자열을 실제로 **해석하는** 핸들러까지 한 화면에 이어진다.
**예산 여유가 있으면** 첫 1~2개 downstream 함수의 본문 앞 12줄까지 함께 싣고, 예산이 모자라면 본문을 포기하고 정의 줄 번호만 남긴다(섹션 자체를 날리지 않는다).

```
## Downstream (2 hops, 2 body heads; class methods listed, not all called)
  → Store  tiny_service/store.py:4  (called at line 10)
  → decode_query  tiny_service/pairs.py:12  (called at line 11)
    ```python
      12| def decode_query(text):
      13|     return dict(decode_pair(part) for part in text.split("&") if part)
    ```
    → decode_pair  tiny_service/pairs.py:16
  → Store.upsert  tiny_service/store.py:8  (called at line 12)
    ```python
       8|     def upsert(self, key, value):
       9|         self._items[key] = value
      10|         return value
    ```
```

`focus`의 `## Depth 2`도 같은 규칙을 쓴다 — 이름만 나열하다가 예산이 남으면 2홉 함수 본문 하나를 붙인다.

### 범용 유틸은 본문을 싣지 않는다

본문은 **그 질문의 흐름에 속한 함수에만** 붙는다. `read_text`·`resolve`·`retry_io`처럼 여러 곳에서 두루 쓰이는 유틸은 정의 줄만 남기고 본문을 건너뛴다(줄 끝에 `· util module, body skipped`). 판별은 두 신호다.

1. **모듈 이름이 역할이면 유틸** — `utils.py`, `fsutil.py`, `config.py`, `helpers.py`, `types.py` … 이름을 역할로 붙인 모듈은 어디서나 불리라고 있는 것이고, `retry_io`(호출자 2명)처럼 허브 통계로는 잡히지 않는 저수준 헬퍼가 여기 들어간다.
2. **고빈도 허브 + 흔한 이름** — 프로덕션 호출 파일이 5개 이상이거나 호출자가 8명 이상이면서, 그 이름이 다른 타입의 동명 메서드로도 불리면(`read_text`는 `Path.read_text`, `resolve`는 `Path.resolve`, `get`은 `dict.get`이 호출자의 절반 이상) 이 정의가 흐름의 핵심일 리 없다.

반대로 `parse`처럼 도메인 모듈의 실제 흐름인 심볼은 호출자가 많아도 본문이 남는다 — 그 이름으로 불리는 곳이 정말 그 함수를 import한 코드이기 때문이다. 본문 자리는 걸린 만큼 다음 후보로 넘어가므로, 첫 후보가 유틸이고 둘째가 도메인 함수면 둘째가 본문을 받는다.

```
## Downstream (2 hops, definitions only, 1 util left as lines; class methods listed, not all called)
  → retry_io  tiny_service/fsutil.py:8  (called at line 5)  · util module, body skipped
```

`## Tests holding the pattern`은 검색어를 이미 담고 있는 테스트를 따로 모아 준다. 회귀 테스트는 대개 깨지는 문자열을 그대로 갖고 있어서, 고칠 곳과 그 테스트가 한 번에 보인다.

## 사용 기록 — `.ctxmap/usage.jsonl`과 `stats`

`map`·`focus`·`find`는 실행될 때마다 `.ctxmap/usage.jsonl`에 한 줄을 덧붙인다. CLI든 MCP든 같은 자리에 쌓이고 `source`로 구분한다.

```json
{"ts": "2026-12-11T20:33:00+09:00", "cmd": "find", "target": "handle", "tokens": 979, "ms": 180, "source": "cli"}
```

인덱스(`index.db`)는 캐시라서 깨지면 통째로 재구축되지만, 기록은 별도 append-only 파일이라 인덱스를 지워도 살아남는다. 쓰기가 실패해도(읽기 전용 체크아웃·디스크 가득) 쿼리는 그대로 돌아가고, 깨진 줄은 읽을 때 건너뛴다.
`CTXMAP_NO_LOG=1`이면 아예 남기지 않는다. 추적 대상도 아니다(`.ctxmap/`은 `.gitignore`·인덱서 양쪽에서 제외).

`ctxmap stats`는 인덱스 수치 아래에 누적 사용량을 함께 보여 준다. 기록이 없으면 0회라고 알린다.

```
usage       8 calls · avg 446 tok · avg 306 ms (cli 8)
  map        4 runs · avg    188 tok · avg   444 ms
  focus      2 runs · avg    691 tok · avg   152 ms
  find       2 runs · avg    716 tok · avg   181 ms
```

## 토큰 예산 규칙

섹션을 **우선순위 순서**로 채우고, 예산을 넘는 첫 섹션에서 자른 뒤 그 아래는 모두 버린다(깔끔한 절단).

```
source(대상 본문)  >  callers/callees(깊이 1, 실제 스니펫)  >  tests  >  history  >  depth-2(이름만)
```

* 첫 섹션(`source`)은 버리지 않고 예산에 맞게 잘라 낸다(파일 포커스는 `symbols` 아웃라인까지 must-keep).
* 출력 끝에 `[tokens ~N / budget · tokenizer]`와 `trimmed: …`를 항상 표시해, 잘렸는지 숨기지 않는다.

## 노이즈 제어 (이름 기반 그래프의 한계를 줄이는 장치)

* `db.execute(...)`, `conn.fetchone()` 같은 **커서 호출은 call 엣지로 만들지 않는다**(수신자 이름+메서드 조합).
* 호출자 목록은 **대상 모듈을 import한 파일**만 보여 준다. 나머지는 `(+N name-only matches hidden)`으로만 알린다.
* 허브 랭킹은 테스트 호출자를 빼고, **정의와 같은 언어의 호출자**만 세며, 짧고 흔한 이름(`get`, `all`, `set`)이 여러 파일에 중복 정의돼 있으면 뒤로 미룬다.

## 실측 (2026-12-11)

`ctxmap` 저장소 자기 자신을 인덱싱한 값이다. 재현: `.venv/bin/python bench.py . --target focus_payload --target update --target fit`

| | 값 |
| --- | --- |
| 파일 / 심볼 / 엣지 | 24 / 229 / 1,883 |
| 인덱스 크기 | 288 KiB |
| 최초 전체 인덱싱 | 0.73 s wall (엔진 0.27 s, 파싱 0.11 s) |
| 변경 없을 때 증분 체크 | **23.6 ms** (엔진, 5회 중앙값) |
| `focus focus_payload` | 1,829 tok vs 19,342 tok (90.5%↓) |
| `focus update` | 1,637 tok vs 27,491 tok (94.0%↓) |
| `focus fit` | 1,219 tok vs 14,028 tok (91.3%↓) |

"관련 파일 전체"는 focus가 실제로 보여 주는 파일(정의 파일 + 호출자 파일 + 테스트 파일)을 통째로 읽은 양이다. 증분 체크는 실행마다 20~24 ms 범위에서 흔들린다(파일 24개 stat + git ls-files).

CLI 프로세스 기준 벽시계 시간은 tiktoken 임포트 때문에 여기에 +0.3초 정도 붙는다(`CTXMAP_TOKENIZER=chars`면 절반). MCP 서버처럼 오래 떠 있는 프로세스에서는 한 번만 지불된다.

`find`는 같은 저장소에서 `ctxmap find "budget" --root . --budget 1800` → 히트 114개가 55개 심볼·16개 파일로 묶여 **1,744 / 1,800토큰**, 검색 52 ms(git-grep 백엔드)에 나왔다. 114줄을 raw grep으로 보는 것보다 호출자·테스트·다운스트림이 함께 온다.

`samples/`의 출력 예시는 `python samples/make_samples.py`가 임시 디렉터리에 만드는 작은 데모 프로젝트(`tiny-service`)에서 뽑는다. 저장소 이름과 파일 경로는 모두 이 데모의 것이다.

## 한계 (의도적으로 남긴 것)

* **이름 기반 해석**: `self.x()` / `obj.x()`의 수신자 타입을 모른다. 같은 이름이 여러 곳에 있으면 `[also matched]`로 후보를 알리고, import 관계·언어·정의 위치로 최선을 고른다.
* **미추적 파일 포함**: 새 파일은 인덱싱되지만 `find --backend git`(`git grep`)만은 추적 파일 안에서만 찾는다. `rg`/`python` 백엔드는 미추적 파일도 검색한다.
* **Python/JS/TS만**: 그 외 언어는 인덱스에서 제외된다(파일 목록에도 안 들어감).
* **인덱스는 캐시**: `journal_mode=OFF`, `synchronous=OFF`로 속도를 택했다. 깨지면 자동으로 전체 재구축한다.
* 파일 포커스에서 호출자 섹션은 예산이 빠듯하면 잘린다(아웃라인+핵심 본문이 우선).
* `find`는 정규식이다. `section=`처럼 메타문자가 없는 패턴은 그대로, `&`·`(` 같은 글자는 이스케이프한다.
* `find`의 랭킹은 "심볼 이름에 검색어가 있는가"에 크게 기대므로, 어느 심볼 이름에도 없는 검색어는 히트 수와 호출자 수로만 줄을 세운다.
* `find`의 `## Downstream`도 이름 기반 호출 그래프의 2홉이라, 동적 디스패치나 간접 호출은 놓친다.
* **유틸 필터도 이름 기반**: `config.py`에 있는 진짜 도메인 함수나 `get`·`request`처럼 흔한 이름의 메서드는 downstream 본문에서 빠질 수 있다(정의 줄은 남고, 자리는 다음 후보가 받는다). 필요하면 `focus <심볼>` 한 번이면 된다.

## 파일 구조

```
ctxmap/
  ctxmap/__init__.py      버전
  ctxmap/__main__.py      python -m ctxmap
  ctxmap/cli.py           argparse: map/focus/find/index/stats/serve
  ctxmap/store.py         스키마·증분 갱신·tests 엣지·카운트 캐시
  ctxmap/langs.py         tree-sitter 추출(Python/JS/TS): 심볼·calls·imports·inherits
  ctxmap/query.py         map/focus 페이로드, 심볼 해석, 노이즈·유틸 필터, 1-hop~3-hop 테스트
  ctxmap/find.py          rg/git/python 검색, 심볼 그룹핑·랭킹, find 페이로드
  ctxmap/render.py        토큰 계수·예산 절단
  ctxmap/gitx.py          git log·status 조회
  ctxmap/usage.py         .ctxmap/usage.jsonl 사용 기록(append)·집계
  ctxmap/mcp_server.py    stdio JSON-RPC MCP 서버 (map/focus/find) + `instructions`
  ctxmap/ui.py            `ctxmap ui`: 읽기 전용 HTTP 뷰어(색인 펼치기·노드 고르기)
  ctxmap/ui_static/       뷰어 정적 자산 ctxmap.js·ctxmap.css (패키지에 포함)
  tests/                  pytest 94개 (증분·tests 엣지·예산·추출·MCP·find·백엔드·미추적·작업트리·downstream 본문·유틸 필터·사용 기록·UI)
  bench.py                실측 스크립트
  samples/                데모 프로젝트에서 뽑은 실제 출력 3개 + 재생성 스크립트
  LICENSE                 MIT
```

## 라이선스

MIT © 2026 Yunjong Jang. [LICENSE](LICENSE) 참고.
