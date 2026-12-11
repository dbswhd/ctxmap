# ctxmap

[English](README.md) | [한국어](README.ko.md)

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-1f2933)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-b5581a)](LICENSE)
[![MCP compatible](https://img.shields.io/badge/MCP-stdio%20%7C%20JSON--RPC-1f2933)](https://modelcontextprotocol.io)
[![PyPI: ctxmap-mcp](https://img.shields.io/badge/PyPI-ctxmap--mcp-3775A9)](https://pypi.org/project/ctxmap-mcp/)

코드베이스를 **토큰 예산 안에 들어가는 컨텍스트 한 장**으로 바꿔 주는 CLI/MCP 도구다.
에이전트에게 저장소를 통째로 읽히는 대신, 지금 질문에 필요한 심볼과 그 주변만 잘라서 준다.
코드 그래프를 이름으로만 나열하는 도구가 아니라, 바로 읽고 쓸 수 있는 소스 조각을 예산에 맞춰 고른다.

![ctxmap ui: 이 저장소의 호출 그래프, 허브 심볼에 이름표](docs/preview-graph.png)

## 무엇을 줄이는가

에이전트가 "`focus_payload`는 어디서 만들어지고 누가 부르나"를 확인하는 보통의 경로는 이렇다.

1. `rg -n focus_payload` → 10개 파일에 27줄, 그중 대부분은 문서와 테스트.
2. 정의가 있는 파일을 읽고, 부르는 파일 세 개를 더 읽는다.
3. 호출자 중 하나의 이웃이 궁금해서 네 번째 파일을 읽는다.
4. 그때쯤 컨텍스트의 대부분이 import문과 docstring, 질문과 무관한 코드로 나가 있다.

`ctxmap focus focus_payload`는 이걸 한 번에 답한다. 함수 본문, 호출자는 파일 전체가 아니라 호출 줄, 테스트는 테스트 본문, 그리고 downstream이 이름 기반이라 빠진 곳이 있을 수 있다는 단서까지. 같은 저장소, 같은 질문에 **`rg` + 파일 읽기 5회 / 17,136토큰** 대 **`ctxmap` 1회 / 1,896토큰**이다(아래 실측).

## 하는 일

1. **증분 SQLite 인덱스** (`.ctxmap/index.db`) — `git ls-files --cached --others --exclude-standard` + `mtime_ns/size` 비교로 바뀐 파일만 다시 파싱한다. `.gitignore`는 그대로 존중하면서 아직 `git add`하지 않은 새 파일도 바로 인덱싱한다.
2. **`map`** — 엔트리포인트·허브 심볼·모듈 구성·최근 커밋을 1,200토큰 안에. `git status`로 지금 수정 중인 파일(`## Working tree`)이 있으면 맨 앞에 붙고, 그 파일에 정의된 허브는 랭킹 가중치를 받는다.
3. **`focus`** — 심볼 하나(또는 파일 하나)에 대해 **실제 소스 본문 + 호출자/피호출자의 실제 코드 스니펫 + 매핑된 테스트 + git 이력**을 1,800토큰 안에.
4. **`find`** — 문자열 검색 결과를 **심볼 단위로 묶어** 소스·호출자·테스트·다운스트림까지 1,800토큰 안에.
5. **`serve`** — 같은 세 가지를 MCP 도구(`ctxmap_map`·`ctxmap_focus`·`ctxmap_find`)로 stdio에 노출하고, MCP 클라이언트 안에서 세션을 끊는 경우를 위해 `handoff_read`·`handoff_write`도 함께 내보낸다. SDK 의존성은 없다.
6. **`ui`** — 같은 색인을 브라우저에서 그래프로 보는 읽기 전용 뷰어. `mode=ro`로만 읽고 아무것도 쓰지 않는다.
7. **사용 기록** — `map`/`focus`/`find`가 실행될 때마다 `.ctxmap/usage.jsonl`에 출력 토큰·소요 시간을 남기고, `stats`가 명령별 횟수와 평균을 함께 보여 준다(인덱스를 재구축해도 기록은 남는다). 후크가 남긴 `.ctxmap/session`이 있으면 어느 에이전트 대화의 호출인지도 함께 적히고, `ctxmap usage --sessions`가 세션별로 묶는 데다 Claude Code 자신의 로그에서 요청당 컨텍스트와 150k 초과 비중까지 읽어 붙인다.
8. **`handoff`** — 세션을 끊기 전에 `docs/HANDOFF.md`(목표·지금까지·다음 한 수·건드린 파일·정한 것·열린 것·금지)를 남기고, 다음 세션이 그 뒤로 무엇이 움직였는지(커밋·미커밋·새 파일·없어진 파일)와 **"다음 한 수"가 이미 되어 있는지**를 한 번에 본다.
9. **`hook`** — Claude Code·Codex·Antigravity가 같은 노트를 읽고 쓰는 단일 진입점(`session-start`는 두 줄 브리프, `stop`은 자동 작성, 트랜스크립트의 컨텍스트가 `CTXMAP_CONTEXT_WARN`(기본 150k)을 넘으면 Claude Code의 `systemMessage`로 한 줄 안내 — 정지는 막지 않는다). 세션이 노트 없이 끝나거나 눈먼 채로 시작하지 않는다. `hook install`이 그 항목을 세 도구의 전역 설정에 써 넣는다.

파서는 tree-sitter로 Python/JS/TS를 읽고, 검색은 ripgrep이 있으면 쓰고 없으면 `git grep`, 그다음 순수 파이썬으로 내려간다.
`tiktoken`이 있으면 cl100k_base로 토큰을 세고, 없거나 오프라인이면 휴리스틱 계수로 폴백한다.

## 설치

```bash
pip install ctxmap-mcp          # 배포 이름. 실행 명령은 `ctxmap`
```

설치 없이 바로:

```bash
uvx --from ctxmap-mcp ctxmap serve --root /path/to/repo
```

소스에서:

```bash
git clone https://github.com/dbswhd/ctxmap
cd ctxmap
python3 -m venv .venv                  # 또는 uv venv .venv
.venv/bin/python -m pip install -e ".[tokens,dev]"
```

`tokens`는 tiktoken, `dev`는 pytest다. ripgrep 바이너리까지 venv 안에 넣고 싶으면 `-e ".[tokens,dev,rg]"`로 설치하면 `.venv/bin/rg`가 생긴다. 시스템에 `rg`가 이미 있으면 굳이 필요 없다. `docs`는 미리보기 이미지를 다시 그릴 때 쓰는 Pillow·numpy다. 요구 사항은 Python 3.11 이상이다.

## 빠른 시작

```bash
ctxmap map   --root ~/src/my-project                       # 지도, 1,200 토큰
ctxmap focus handle_payload --root ~/src/my-project        # 심볼 하나, 1,800 토큰
ctxmap focus tiny_service/app.py --root ~/src/my-project   # 파일: 파일 전체(짧으면) 또는 핵심 본문
ctxmap find  "(TODO|FIXME)" --root ~/src/my-project        # 검색, 심볼 단위로 묶어서
ctxmap serve --root ~/src/my-project                       # MCP 서버 (stdio)
ctxmap ui    --root ~/src/my-project                       # :8765 에서 그래프 뷰어
ctxmap handoff --root ~/src/my-project                      # 지난 세션 노트 이후 무엇이 움직였는지
ctxmap handoff --set --stdin --root ~/src/my-project        # 끊기 전에 직접 노트 쓰기
ctxmap handoff --brief --root ~/src/my-project              # 두 줄, SessionStart 후크용
ctxmap usage --sessions --root ~/src/my-project             # 세션별 토큰
```

`map`/`focus`/`find`는 **쿼리 직전에 자동으로 증분 갱신**한다. 별도 `index` 호출은 필요 없다. 토큰을 쓰지 않고 색인만 만들고 싶으면 `ctxmap index`, 처음부터 다시 만들려면 `--full`이다.

여러 파일을 추적하다 심볼 색인이 없는 텍스트 파일에 닿으면 `ctxmap focus deploy/service.yml:20-35`로 해당 줄과 Git 변경분을 같은 토큰 예산 안에서 볼 수 있다. 경로만 넘기면 앞부분을 보여준다. Git이 추적하거나 무시하지 않는 UTF-8 파일만 사용하며 바이너리, dotenv, 심볼릭 링크, 레포 밖 경로는 제외한다. 설정이나 문서 하나만 읽을 때는 직접 읽는다.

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

## 구조

```mermaid
flowchart LR
    LS["git ls-files<br/>tracked + untracked<br/>.gitignore honoured"] --> TS["tree-sitter<br/>Python · JS · TS"]
    LS -->|"mtime_ns + size"| INC["incremental check"]
    INC --> TS
    TS --> DB[(".ctxmap/index.db<br/>files · symbols · edges")]
    DB --> MAP["map<br/>1,200 tok"]
    DB --> FO["focus<br/>1,800 tok"]
    DB --> FI["find<br/>1,800 tok"]
    DB --> SV["serve<br/>MCP · stdio"]
    DB --> UI["ui<br/>read-only"]
    RG["ripgrep → git grep → python"] --> FI
    FI -. "이 줄을 가진 심볼은 누구인가" .-> DB
    MAP --> OUT["에이전트에게 가는<br/>컨텍스트 한 장"]
    FO --> OUT
    FI --> OUT
```

```sql
files(path, mtime_ns, size, lang)
symbols(id, file, name, qualname, kind, start_line, end_line, sig)   -- kind: module|function|class|method
edges(src_id, dst_name, kind, line, member)                           -- kind: calls|imports|inherits|tests
alias_calls(src_id, dst_name, dst_module, line, kind)                  -- 명시적 import 연결 (calls | imports)
meta(key, value)                                                      -- 엔트리포인트 플래그, 카운트 캐시
```

* 파일마다 `module` 심볼을 하나 두고, 모듈 수준 호출/임포트의 `src_id`로 쓴다.
* 일반 호출은 이름으로 연결하고 정의 후보가 여럿이면 표시한다. 명시적인 Python import나 상대 경로 ES named import의 별칭이 레포 내 정의 하나로 해석되면 호출부에 `[import alias]`를 표시한다. 모듈 별칭은 속성 호출까지 잇는다 — `import pkg.sub as m`, `from pkg import sub as m` 모두 `m.fn()`을 `pkg/sub.py`의 `fn`에 연결한다(그 파일이 있을 때만). 파이썬 `from X import a`는 `a`를 어느 모듈에서 가져왔는지도 남기므로, 재export를 만나면 한 홉씩 따라간다 — `pkg/__init__.py`의 `from .sub import fn`이 있으면 `from pkg import fn as f; f()`가 `pkg/sub.py`의 `fn`에 연결된다(최대 3홉, 같은 이름을 두 모듈이 내보내면 연결하지 않음).
* 메서드 호출(`obj.x()`, 모듈 호출 `json.x()`은 제외)은 메서드에만 잇는다. 같은 파일에서는 호출한 쪽의 클래스가 먼저이고, 다른 파일의 여러 클래스가 `x`를 정의하면 선을 긋지 않는다. 테스트 파일의 가짜 클래스는 테스트에서 부를 때만 후보다.
* 내장 컨테이너·문자열 메서드(`d.get()`, `items`, `append`, `join`, JS `map`, `push` 등)는 `self`/`this`나 import한 모듈에 붙은 게 아니면 호출로 기록하지 않는다. `get`을 정의한 클래스 하나에 `dict.get` 호출이 몰리지 않게 하려는 것이다. 이 규칙이 바뀌면 다음 `ctxmap map`이 색인을 처음부터 다시 만든다.
* SQLite 저널을 사용해 동시 조회가 일관된 인덱스를 보도록 한다. 인덱스 손상이 확인되면 사용 기록을 보존하고 인덱스만 다시 만든다.

## 출력 예시

작은 데모 서비스에서 뽑은 `ctxmap map`(`samples/01-map.txt`):

```
# ctxmap map · tiny-service · 14 files · 26 symbols · 70 edges
root /tmp/ctxmap-demo/tiny-service · HEAD ebf8121 feat: report formatting

## Entry points
  tiny_service/cli.py:6                          def main(argv=None)

## Hubs (most called, name-level)
  get                        tiny_service/store.py:12  ← 2 files · 2 calls

## Modules
  tiny_service             9 files   17 symbols     39 edges
  tests                    5 files    9 symbols     31 edges

[index] incremental check 18.9ms · changed 14 · parse 14.9ms

[tokens ~189 / 1,200 · tiktoken:cl100k_base]
```

같은 서비스에서 `ctxmap focus handle`(`samples/02-focus.txt`, 중간 생략):

````
# ctxmap focus · handle (function) · tiny_service/service.py:9-13 · 5 lines

## Source
```python
 9| def handle(payload, store=None):
10|     store = store or Store()
11|     for key, value in decode_query(payload).items():
12|         store.upsert(key, value)
13|     return {key: store.get(key) for key in FIELDS}
```

## Callers (1)
### report  tiny_service/reports.py:8 (call site)
```
 8|     return format_report(handle(payload))
```

## Tests (3 · 1-hop 2 · 3-hop 1)
### test_handle_stores_every_pair  tests/test_service.py:4-5
```python
 4| def test_handle_stores_every_pair():
 5|     assert handle("name=a&count=2") == {"name": "a", "count": "2"}
```

[tokens ~792 / 1,800 · tiktoken:cl100k_base]
````

읽을 곳이 셋이다. 호출자는 파일이 아니라 **호출 줄**로 온다. 테스트는 대상 심볼을 직접 부르는 것(`1-hop`)과 그 심볼을 부르는 함수를 거치는 것(`3-hop`)으로 나뉜다. 마지막 줄은 항상 예산 대비 토큰을 적고, 잘렸으면 어느 섹션이 빠졌는지 말한다 — 조용히 자르지 않는다.

### 증분 갱신

1. `git ls-files --cached --others --exclude-standard`(추적 + 미추적, `.gitignore` 적용) → 코드 확장자만 필터.
2. 각 파일 `stat().st_mtime_ns/size`를 `files` 테이블과 비교.
3. 바뀐 파일만 재파싱·재삽입, 사라진 파일은 `symbols`/`edges`/`files` 행 삭제.
4. 테스트 엣지는 변경이 있을 때만 전역 재계산.

새로 만든 파일을 저장하기만 하면(=`git add` 전) 다음 `map`/`focus`/`find`에서 바로 보인다.
`.gitignore`·`.git/info/exclude`가 제외한 경로는 인덱스에 들어오지 않는다.

## 실측 (2026-12-11)

`ctxmap` 저장소 자기 자신을 인덱싱한 값이다(29개 파일, 330개 심볼, 2,812개 엣지). 재현: `.venv/bin/python bench.py . --target focus_payload --target update --target fit`

| | 값 |
| --- | --- |
| 인덱스 크기 | 396 KiB |
| 최초 전체 인덱싱 | 0.9초 wall (엔진 0.46초, 파싱 0.25초) |
| 변경 없을 때 증분 체크 | **27 ms** (엔진) |
| `focus focus_payload` | 1,829 tok vs 19,719 tok (관련 파일 7개, 90.7%↓) |
| `focus update` | 1,637 tok vs 37,336 tok (파일 15개, 95.6%↓) |
| `focus fit` | 1,487 tok vs 26,543 tok (파일 12개, 94.4%↓) |
| `map` | 저장소 전체 578 tok |

"관련 파일 전체"는 focus가 실제로 보여 주는 파일(정의 파일 + 호출자 파일 + 테스트 파일)을 통째로 읽은 양이다. 증분 체크는 실행마다 20~26 ms 범위에서 흔들린다(파일 stat + git ls-files).

같은 저장소, 같은 질문을 셸 경로와 ctxmap으로 나란히 재면:

| 질문 | `rg` + 파일 읽기 | `ctxmap` |
| --- | --- | --- |
| `focus_payload`는 어디서 만들어지고 누가 부르나 | 5회 호출, 17,136 tok | 1회, 1,896 tok |
| 토큰 예산은 어디서 읽나 | 5회 호출, 23,035 tok | 1회, 1,945 tok |

셸 쪽은 `rg` 한 번에 정의 파일과 가장 가까운 호출자 세 개를 통째로 읽은 값이다(검색이 가리킨 파일보다는 적다). ctxmap 쪽은 기본 예산으로 한 번 실행한 값이다. **벽시계 시간은 이 도구의 자랑이 아니다** — 셸 경로가 약 80 ms, ctxmap이 430 ms다. CLI 프로세스를 새로 띄울 때마다 tiktoken 임포트(약 0.3초)를 다시 내기 때문이고, MCP 서버처럼 오래 떠 있는 프로세스에서는 한 번만 낸다. 차이는 왕복 네 번과 대략 열 배의 토큰이다.

`find`는 같은 저장소에서 `ctxmap find budget --root .` → 히트 123개가 18개 파일에 걸쳐 심볼 단위로 묶여 1,945토큰에 나왔다. 123줄을 그대로 보는 대신 호출자·테스트·다운스트림이 함께 온다.

`samples/`의 출력 예시는 `python samples/make_samples.py`가 임시 디렉터리에 만드는 작은 데모 프로젝트(`tiny-service`)에서 뽑는다. 저장소 이름과 파일 경로는 모두 이 데모의 것이다.

## MCP

```json
{
  "mcpServers": {
    "ctxmap": {
      "command": "uvx",
      "args": ["--from", "ctxmap-mcp", "ctxmap", "serve", "--root", "/path/to/repo"]
    }
  }
}
```

`initialize` / `tools/list` / `tools/call`만 구현한 경량 stdio 서버다. 노출 도구는 다섯 개다. `ctxmap_map`(root, budget), `ctxmap_focus`(target, root, budget), `ctxmap_find`(pattern, root, budget), 그리고 인수인계용 `handoff_read`(root — 노트와 그 뒤의 변경을 한 번에) · `handoff_write`(root, goal, done, next_step, files, decided, open_items, forbid). 넣지 않은 칸은 직전 세션이 쓴 값을 그대로 두므로, "다음 한 수" 한 줄만 말하고 싶은 에이전트가 나머지 여섯 칸을 지우는 일은 없다. Claude Desktop·Cursor 등의 stdio 설정에 위 블록을 넣으면 된다. 프로토콜 버전은 `2024-11-05`다.

`initialize` 응답에는 `instructions`가 함께 실린다(한 문단, 약 140토큰). 에이전트가 도구를 고르기 전에 읽는 자리라, 어떤 일이 ctxmap 몫인지(여러 파일에 걸친 심볼 추적·수정과 호출자·테스트·다운스트림), 어떤 일은 `rg`·`Read`로 끝나는지, ctxmap이 이미 준 본문을 다시 읽지 말라는 것까지 여기에 적어 둔다.

### 에이전트에 심어 두기

MCP를 붙이지 않고 CLI만 쓰는 에이전트라면 `CLAUDE.md`·`AGENTS.md`·`GEMINI.md` 같은 지침 파일에 아래 블록을 그대로 넣으면 된다. `.py`/`.js`/`.ts`/`.tsx`가 섞인 저장소에도 같이 통한다.

```md
`.py`/`.js`/`.ts`/`.tsx` 심볼을 고치거나, 디버깅하려거나, 그 호출자·테스트·다운스트림까지 여러 파일에 걸쳐 봐야 할 때 `ctxmap`을 쓴다.
`ctxmap map` → `ctxmap focus <심볼|파일>` → `ctxmap find <정규식>` 순서이고, MCP 서버를 붙였다면 같은 일을 `ctxmap_map`·`ctxmap_focus`·`ctxmap_find`로 한다.
그보다 작은 일은 `rg`·`Read`로 끝낸다. 단순 문자열·문서·경로의 위치만 찾을 때는 `rg`, 위치를 이미 아는 작은 파일 하나나 함수 하나만 읽을 때는 `Read`·`sed -n`을 직접 쓴다.
이미 받은 본문은 다시 읽지 않는다. `ctxmap_focus`나 `ctxmap_find`가 준 심볼 본문을 `Read`·`sed`·`grep`으로 또 열지 않는다.
```

## `ui` — 에이전트가 받는 것을 브라우저에서

```bash
ctxmap ui --root .                         # http://127.0.0.1:8765/ 를 열고 Ctrl-C까지 돈다
ctxmap ui --root . --port 9000 --no-open   # 포트만 바꾸고 브라우저는 직접 연다
ctxmap ui --root . --host 0.0.0.0          # 같은 네트워크의 다른 기기에서 본다
```

![심볼 하나에 스포트라이트: 호출자·피호출자·테스트만 남고 나머지는 흐려진다](docs/preview-spotlight.png)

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

### `--sessions` — 에이전트 로그까지 합치기

`--sessions`는 ctxmap 호출만으로는 알 수 없는 것을 Claude Code의 세션 로그(`~/.claude/projects/<경로의 /를 -로 바꾼 이름>/*.jsonl`)에서 채운다. `requestId` 기준으로 중복을 지우고(같은 요청이 여러 줄로 기록된다), 서브에이전트(`isSidechain`) 턴은 따로 세며, 요청의 컨텍스트를 `input + cache_creation + cache_read`로 읽는다. 남는 숫자는 세션을 언제 끊어야 하는지를 정하는 쪽이다 — 150k를 넘긴 요청 수와 그들이 모든 컨텍스트 토큰에서 차지하는 비중, 그리고 다섯 구간 분포.

```
$ ctxmap usage --root ~/src/my-project --sessions
usage       3 calls · avg 90 tok · avg 535 ms (cli 3)
sessions    1 · 3 calls · 270 tok
claude      1 session · 7 requests · avg 182,229 tok/request (median 88,800)
claude      subagent 1 request · 214k tok - outside the buckets below
claude      over 150k  3 requests (42.9%) · 86.4% of 1.3M context tokens
claude ctx       ~50k      3 ( 42.9%) ·     84k tok
              50~150k      1 ( 14.3%) ·     89k tok
             150~300k      2 ( 28.6%) ·    402k tok
             300~600k      0 (  0.0%) ·       0 tok
                600k~      1 ( 14.3%) ·    701k tok
claude last 2026-12-10T09:00 · session-aaa · 7 req · avg 182,229 tok
```

`--all-repos`는 이 저장소 폴더 대신 그 기계의 모든 프로젝트를 모으고, `--since YYYY-MM-DD`는 그날 이후 시작한 세션만 남긴다. `--claude-dir`·`CTXMAP_CLAUDE_PROJECTS`로 로그 위치를 바꿀 수 있다. 폴더가 없거나, 파일이 400개를 넘거나, 마지막 jsonl 줄이 쓰다 만 상태여도 오류 대신 한 줄 설명과 더 작은 숫자로 끝난다.

## 세션 인수인계 — `handoff`와 `hook`

긴 세션이 돈을 먹는다. 한 Claude Code 워크플로 실측에서 150k 토큰을 넘긴 세션이 전체 요청의 35%인데 컨텍스트 토큰의 89%를 썼다. `ctxmap handoff`는 세션을 끊는 값을 싸게 만들고, 다음 세션을 정직하게 시작시킨다.

노트는 인덱스의 한 행이 아니라 저장소 안의 `docs/HANDOFF.md`다. 자기가 설명하는 작업과 같이 커밋되니 리뷰에서 "그 세션이 뭐라고 했고 그 뒤에 무슨 일이 있었는지"가 그대로 보인다. 일곱 칸이고, 빈 칸은 지우지 않는다(다음 세션에게 남기는 질문이다).

```
# HANDOFF
<!-- commit: 3f94dc7 · at: 2026-12-12T03:20+09:00 -->
## 목표
## 지금까지
## 다음 한 수
## 건드린 파일
## 정한 것
## 열린 것
## 금지
```

`ctxmap handoff`는 기준선 이후의 움직임을 보여 주고, 마지막 줄을 항상 남긴다:

```
$ ctxmap handoff
note docs/HANDOFF.md · baseline 482e5b6 (+0 commits) · written 36s ago
[stale] 2 changed since 482e5b6
  ?? ctxmap/handoff.py +59 -0  <- next step names it
  M  ctxmap/query.py   +5 -2
[gone] 1 listed in the note, missing now
  D  ctxmap/old_render.py  (in note · not on disk) · did you mean ctxmap/render.py?
[new] 1 not in the note
  ?? ctxmap/handoff.py +59 -0  <- next step names it
[check] next step "ctxmap/handoff.py에 --auto 골격 추가" -> already there: ctxmap/handoff.py (??); decide whether it is done
```

- **stale**은 기준선 커밋이 더 이상 설명하지 못하는 전부다: 그 뒤의 커밋, 스테이지·언스테이지 수정, 추적되지 않는 새 파일. `git diff <커밋>`는 untracked 파일을 못 보므로 `git status --porcelain`을 합친다.
- **gone**/**new**는 노트의 `건드린 파일` 목록과 지금 트리를 비교한다. 없어진 경로에는 같은 디렉토리에서 이름이 가장 가까운 파일 하나를 후보로 붙인다(`difflib`, 0.6).
- **check** 줄이 이 기능의 요점이다: 다음 한 수가 부르는 파일·심볼이 이미 바뀐 목록에 있으면, 지난 세션이 말없이 끝낸 것일 수 있다.
- 노트 파일 자체와 `.ctxmap/`은 세 목록에서 모두 뺀다. 안 그러면 노트가 자기 자신을 작업 중인 파일로 계속 보고한다.
- `--check`는 한 줄만 찍고 낡았으면 종료코드 1(pre-commit·CI), 저장소 밖에서는 0. `--json`은 같은 내용을 데이터로. 기본 출력은 12줄 상한, `--full`이면 전부.

기준선 커밋은 `.ctxmap/index.db`의 `meta` 테이블과 노트 첫 주석 두 곳에 있다. 인덱스는 재구축되는 캐시이므로 오래 남는 사본은 노트다. `.ctxmap/`을 지워도 다음 실행이 파일에서 커밋을 다시 읽는다.

### `--auto` — 끝나는 세션이 스스로 채운다

```bash
ctxmap handoff --auto --transcript ~/.claude/projects/-Users-me-proj/<session>.jsonl   # 출력만
ctxmap handoff --auto --transcript <로그> --write                                      # 저장
```

세션 로그의 마지막 400줄을 뒤에서부터 읽고(로그는 수백 MB라 통째로 파싱하지 않는다), 파일이 증명할 수 있는 칸만 채운다. `목표`는 마지막 실제 user 메시지(도구 결과·`<system-reminder>` 제외, 200자), `지금까지`는 마지막 assistant 메시지, `건드린 파일`은 git에서. `다음 한 수`·`정한 것`·`금지`는 이 모드가 **건드리지 않는다**. 지난 세션이 쓴 금지를 아무 말 없는 후크가 지우면 사고가 난다. 아무도 쓰지 않은 칸에는 지어낸 문장 대신 `_(자동 — 이어받는 세션이 채움)_`이 들어간다. 깨진 줄, 빈 로그, 없는 파일은 "덜 채워짐"일 뿐 실패가 아니다.

쓰기는 임시 파일 + `os.replace`로 하고, 내용이 같으면(섹션 해시) 다시 쓰지 않는다. Codex는 매 턴 notify를 부르므로, 턴마다 새 시각이 찍히면 턴마다 git diff가 생긴다.

### `--brief` — SessionStart 후크가 넣는 것

두 줄, 파일 이름 없이 약 35토큰(120을 넘으면 테스트 실패), 노트가 없으면 "없음" 안내 대신 아무것도 출력하지 않는다:

```
HANDOFF 482e5b6 2026-12-12T03:33 · 다음: ctxmap/handoff.py에 --auto 골격 추가 · 이미 있음 1
변경 2 · 없어짐 1 · 새 파일 0  (자세히: ctxmap handoff)
```

이름은 한 명령 거리에 있다. 노트 전체를 주입하는 건 노이즈이고, 노트가 있다는 걸 아는 에이전트는 읽을 수 있다.

### `hook` — 세 도구, 세 가지 형식

```bash
ctxmap hook session-start                        # Claude Code SessionStart (stdin JSON)
ctxmap hook stop                                 # Claude Code Stop / PreCompact
ctxmap hook stop --agent codex                   # Codex notify: 페이로드가 마지막 argv
ctxmap hook stop --agent antigravity             # Antigravity Stop (stdin JSON)
```

| | 페이로드 | `session-start` 출력 | `stop` 출력 |
| --- | --- | --- | --- |
| Claude Code | stdin JSON (`session_id`, `cwd`, `transcript_path`) | 브리프 평문 | 없음, 컨텍스트 기준을 넘으면 `{"systemMessage": …}` 한 줄 |
| Codex | 마지막 argv JSON (`thread-id`, `cwd`, `input-messages`, `last-assistant-message`) | — (시작 이벤트 없음) | 없음 |
| Antigravity | stdin JSON (`conversationId`, `cwd`, `transcriptPath`, `fullyIdle`) | `{"injectSteps":[{"systemMessage":{"systemMessage":"…"}}]}` | `{}` (`{"decision":"continue"}`는 절대 안 됨) |

모든 후크는 종료코드 0이고 예외를 스스로 삼킨다. 실패하는 후크는 에이전트 세션을 망가뜨린다. 페이로드의 `cwd`는 저장소 루트까지 올려서 쓰므로, 에이전트가 어느 하위 디렉토리에서 놀았든 노트는 한 곳에 쌓인다. Antigravity의 `Stop`은 `fullyIdle`이 false면 건너뛴다(세션이 아직 안 끝났다).

### `stop` — 컨텍스트가 이미 선을 넘었을 때 한 줄

노트가 세션을 싸게 끊는 쪽이라면, 이건 나머지 반쪽 — 끊을 때가 됐다고 사람에게 말해 주는 쪽이다. `stop`은 `--auto`가 이미 읽는 트랜스크립트 꼬리에서 가장 최근 메인 체인 요청을 찾고(서브에이전트의 `isSidechain` 턴은 세지 않는다. 같은 창을 나눠 쓸 뿐 대화를 키우지 않는다), 그 요청의 `input + cache_creation + cache_read`를 `CTXMAP_CONTEXT_WARN`(기본 `150_000`, `0`이면 끔)과 견준다:

```
$ ctxmap hook stop
{"continue": true, "suppressOutput": false, "systemMessage": "ctxmap: context 164k (>150k) — /clear로 새 세션을 열면 docs/HANDOFF.md에서 이어집니다"}
```

`systemMessage`는 턴을 살려 두지 않고 사람에게 닿는 유일한 Claude Code 출력이다. 종료코드 0인 후크의 평문 stdout·stderr는 아무에게도 닿지 않고("Claude never sees stderr from a hook that exits 0"), `decision`·`hookSpecificOutput.additionalContext`는 턴을 끝내는 대신 Claude를 다시 일하게 한다. 기준 미만이면 예전과 똑같이 무출력이고, `PreCompact`로 불렸을 때도 조용하다(이미 끊는 중이다). 파일이 없거나 JSON 한 줄이 깨졌거나 usage가 없는 페이로드는 0토큰이지 에러가 아니다. Antigravity는 `{}` 그대로 — 그쪽 `Stop` 응답에는 `decision`/`reason`밖에 없고, 사람이 보는 문구는 `"continue"`와 함께 오기 때문에(매 턴 에이전트를 다시 일하게 하는 후크가 된다) 그대로 둔다.

후크는 어느 대화의 호출인지도 `.ctxmap/session`(`{id, agent, started}`)에 남긴다. 이 파일이 있으면 `usage.record()`가 각 줄에 `session`·`agent`를 더하고, 없거나 깨졌으면 둘 다 생략해 옛 로그도 그대로 읽힌다. `ctxmap usage`는 최신 세션 한 줄을, `--sessions`는 세션마다 호출 수·토큰 합계·시간 범위를 보여 준다.

### `hook install` — 세 도구 설정에 한 번에 붙이기

```bash
ctxmap hook install                            # 이미 깔린 도구만 (~/.claude, ~/.codex, ~/.gemini)
ctxmap hook install --agent claude --dry-run   # 바뀔 경로와 키만 보고 쓰지 않음
ctxmap hook uninstall                          # ctxmap 항목만 제거, 다른 훅은 그대로
```

덮어쓰지 않고 병합한다. 무관한 키·훅·주석은 남고, 바뀌는 파일은 `<이름>.bak.<타임스탬프>`로 백업한 뒤 원자적으로 교체하며, Codex의 `notify`가 다른 값으로 이미 잡혀 있으면 `--force` 없이는 건드리지 않는다.

## `map`의 세부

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

`## Tests holding the pattern`은 검색어를 이미 담고 있는 테스트를 따로 모아 준다. 회귀 테스트는 대개 깨지는 문자열을 그대로 갖고 있어서, 고칠 곳과 그 테스트가 한 번에 보인다.

### 범용 유틸은 본문을 싣지 않는다

본문은 **그 질문의 흐름에 속한 함수에만** 붙는다. `read_text`·`resolve`·`retry_io`처럼 여러 곳에서 두루 쓰이는 유틸은 정의 줄만 남기고 본문을 건너뛴다(줄 끝에 `· util module, body skipped`). 판별은 두 신호다.

1. **모듈 이름이 역할이면 유틸** — `utils.py`, `fsutil.py`, `config.py`, `helpers.py`, `types.py` … 이름을 역할로 붙인 모듈은 어디서나 불리라고 있는 것이고, `retry_io`(호출자 2명)처럼 허브 통계로는 잡히지 않는 저수준 헬퍼가 여기 들어간다.
2. **고빈도 허브 + 흔한 이름** — 프로덕션 호출 파일이 5개 이상이거나 호출자가 8명 이상이면서, 그 이름이 다른 타입의 동명 메서드로도 불리면(`read_text`는 `Path.read_text`, `resolve`는 `Path.resolve`, `get`은 `dict.get`이 호출자의 절반 이상) 이 정의가 흐름의 핵심일 리 없다.

반대로 `parse`처럼 도메인 모듈의 실제 흐름인 심볼은 호출자가 많아도 본문이 남는다 — 그 이름으로 불리는 곳이 정말 그 함수를 import한 코드이기 때문이다. 본문 자리는 걸린 만큼 다음 후보로 넘어가므로, 첫 후보가 유틸이고 둘째가 도메인 함수면 둘째가 본문을 받는다.

## 토큰 예산 규칙

섹션을 **우선순위 순서**로 채우고, 예산을 넘는 첫 섹션에서 자른 뒤 그 아래는 모두 버린다(깔끔한 절단).

```
source(대상 본문)  >  callers/callees(깊이 1, 실제 스니펫)  >  tests  >  history  >  depth-2(이름만)
```

* 첫 섹션(`source`)은 버리지 않고 예산에 맞게 잘라 낸다(파일 포커스는 `symbols` 아웃라인까지 must-keep).
* 토큰 예산에 여유가 있으면 출력 끝에 `[tokens ~N / budget · tokenizer]`와 `trimmed: …`를 표시한다. JSON에는 최종 출력의 토큰 수와 잘린 섹션 목록을 항상 포함한다.

## 노이즈 제어 (이름 기반 그래프의 한계를 줄이는 장치)

* `db.execute(...)`, `conn.fetchone()` 같은 **커서 호출은 call 엣지로 만들지 않는다**(수신자 이름+메서드 조합).
* 호출자 목록은 **대상 모듈을 import한 파일**만 보여 준다. 나머지는 `(+N name-only matches hidden)`으로만 알린다.
* 허브 랭킹은 테스트 호출자를 빼고, **정의와 같은 언어의 호출자**만 세며, 짧고 흔한 이름(`get`, `all`, `set`)이 여러 파일에 중복 정의돼 있으면 뒤로 미룬다.

## 한계 (의도적으로 남긴 것)

* **이름 기반 해석**: `self.x()` / `obj.x()`의 수신자 타입을 모른다. 같은 이름이 여러 곳에 있으면 `[also matched]`로 후보를 알리고, import 관계·언어·정의 위치로 최선을 고른다.
* **Python/JS/TS만**: 그 외 언어는 인덱스에서 제외된다(파일 목록에도 안 들어감).
* **미추적 파일 포함**: 새 파일은 인덱싱되지만 `find --backend git`(`git grep`)만은 추적 파일 안에서만 찾는다. `rg`/`python` 백엔드는 미추적 파일도 검색한다.
* **인덱스는 캐시**다. SQLite가 손상을 확인하면 인덱스를 다시 만들고 `usage.jsonl`은 보존한다. 쓰기 잠금 충돌은 오류로 표시한다.
* 파일 포커스에서 호출자 섹션은 예산이 빠듯하면 잘린다(아웃라인+핵심 본문이 우선).
* `find`는 정규식이다. `section=`처럼 메타문자가 없는 패턴은 그대로, `&`·`(` 같은 글자는 이스케이프한다.
* `find`의 랭킹은 "심볼 이름에 검색어가 있는가"에 크게 기대므로, 어느 심볼 이름에도 없는 검색어는 히트 수와 호출자 수로만 줄을 세운다.
* `find`의 `## Downstream`도 이름 기반 호출 그래프의 2홉이라, 동적 디스패치나 간접 호출은 놓친다.
* **유틸 필터도 이름 기반**: `config.py`에 있는 진짜 도메인 함수나 `get`·`request`처럼 흔한 이름의 메서드는 downstream 본문에서 빠질 수 있다(정의 줄은 남고, 자리는 다음 후보가 받는다). 필요하면 `focus <심볼>` 한 번이면 된다.

## 개발

```bash
.venv/bin/python -m pytest tests -q          # 168개
.venv/bin/python bench.py .                  # 위 실측 수치
python samples/make_samples.py               # samples/ 재생성
python docs/make_preview.py --root .         # 미리보기 이미지 2장 재생성
```

`docs/make_preview.py`는 `ctxmap.ui.graph()`가 주는 데이터를 뷰어와 같은 힘 기반 배치, 같은 이름표·화살표 규칙, 같은 색으로 그린다. 브라우저 없이 색인에서 바로 재현된다.

```
ctxmap/
  ctxmap/__init__.py      버전
  ctxmap/__main__.py      python -m ctxmap
  ctxmap/cli.py           argparse: map/focus/find/index/stats/serve/ui
  ctxmap/store.py         스키마·증분 갱신·tests 엣지·카운트 캐시
  ctxmap/langs.py         tree-sitter 추출(Python/JS/TS): 심볼·calls·imports·inherits
  ctxmap/query.py         map/focus 페이로드, 심볼 해석, 노이즈·유틸 필터, 1-hop~3-hop 테스트
  ctxmap/find.py          rg/git/python 검색, 심볼 그룹핑·랭킹, find 페이로드
  ctxmap/render.py        토큰 계수·예산 절단
  ctxmap/gitx.py          git log·status 조회
  ctxmap/usage.py         .ctxmap/usage.jsonl 사용 기록(append)·집계, .ctxmap/session, Claude 세션 로그
  ctxmap/handoff.py       docs/HANDOFF.md: 쓰기·읽기·움직임·--auto·--brief·후크 진입점
  ctxmap/hooks.py         hook install/uninstall: 세 도구 전역 설정 병합·백업·복원
  ctxmap/mcp_server.py    stdio JSON-RPC MCP 서버 (map/focus/find) + `instructions`
  ctxmap/ui.py            `ctxmap ui`: 읽기 전용 HTTP 뷰어(색인 펼치기·노드 고르기)
  ctxmap/ui_static/       뷰어 정적 자산 ctxmap.js·ctxmap.css (패키지에 포함)
  tests/                  pytest 202개 (증분·tests 엣지·예산·추출·MCP·find·백엔드·미추적·작업트리·downstream 본문·유틸 필터·사용 기록·Claude 로그·UI)
  bench.py                실측 스크립트
  samples/                데모 프로젝트에서 뽑은 실제 출력 3개 + 재생성 스크립트
  docs/                   미리보기 이미지 2장 + 재생성 스크립트
  LICENSE                 MIT
```

## 라이선스

MIT © 2026 Yunjong Jang. [LICENSE](LICENSE) 참고.
