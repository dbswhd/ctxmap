# ctxmap

[English](README.md) | [한국어](README.ko.md)

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-1f2933)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-b5581a)](LICENSE)
[![MCP compatible](https://img.shields.io/badge/MCP-stdio%20%7C%20JSON--RPC-1f2933)](https://modelcontextprotocol.io)
[![PyPI: ctxmap-mcp](https://img.shields.io/badge/PyPI-ctxmap--mcp-3775A9)](https://pypi.org/project/ctxmap-mcp/)

`ctxmap` turns a repository into a context pack that fits a token budget: an incremental SQLite index behind a CLI (`map`, `focus`, `find`), an MCP server, and a read-only graph viewer.

It does not hand an agent whole files. For a question about a symbol it returns that symbol's real source, the call sites of its callers and callees, the tests that exercise it, and the commit that last touched it — inside a budget you set, with the trimming declared at the end.

![ctxmap ui: the call graph of this repository, hubs labelled](docs/preview-graph.png)

## The problem it removes

An agent asked "where is `focus_payload` built, and what calls it?" does roughly this:

1. `rg -n focus_payload` → 27 hits across 10 files, most of them in docs and tests.
2. Reads the file with the definition, then three files that call it.
3. Reads a fourth because one caller's neighbour turned out to matter.
4. By then most of the context is spent on imports, docstrings and code that has nothing to do with the question.

`ctxmap focus focus_payload` finds the source, callers and tests in one request. For long functions it can keep caller and test locations in place of snippets. If the pack says `trimmed:`, try `ctxmap focus focus_payload --budget 3600` for more detail.

## What it does

- **Incremental index.** `.cache/ctxmap/index.db` holds files, symbols and edges (calls, imports, inherits, tests). A query compares `mtime_ns` and `size` against the index and reparses only what changed — a 27 ms check on the repository below. Newly created files count as soon as they are saved, `git add` not required, while `.gitignore` is still honoured.
- **`map`** — entry points, hub symbols, module sizes and recent commits in 1,200 tokens. Files you are editing come first, with their added/removed line counts.
- **`focus`** — one symbol or one file: source, callers and callees at depth 1 with real snippets, mapped tests, git history, all inside 1,800 tokens.
- **`find`** — a text search (ripgrep, `git grep`, or a plain Python scan) regrouped by symbol, so the hits arrive with their owners, callers, tests and two hops of downstream instead of as raw lines.
- **`serve`** — the same three operations as MCP tools (`ctxmap_map`, `ctxmap_focus`, `ctxmap_find`) over stdio, no SDK dependency, plus `handoff_read` / `handoff_write` so a session that ends inside an MCP client still reads the last note and leaves its own.
- **`ui`** — the pack the agent gets, in the browser: pick a symbol on the call graph and see its focus pack, token by token.
- **`stats` / `usage`** — index counters plus how many tokens and milliseconds `map`/`focus`/`find`/`read`/`inspect` have actually spent, logged to `.cache/ctxmap/usage.jsonl`; `usage --sessions` groups those calls by the agent conversation the SessionStart hook recorded (`--current`, `--json`). `read`/`inspect` log at the top of the Git repository around the working directory (path only, never the query or content), and `usage` without `--root` includes that log from any subfolder.
- **`handoff`** — a session that is about to be cut short writes `docs/HANDOFF.md` (goal, done, next step, files, decisions, open questions, prohibitions). The next session reads it back with what changed since: staged, uncommitted, untracked and gone files, plus the one line that matters — is the "next step" the note names already in the tree?
- **`hook`** — a `SessionStart` hook for Claude Code and Antigravity that prints the two-line brief in a repository that has a note. It only reads and creates no file; the agent writes the note itself with `handoff_write` before it stops. `hook install` writes the entry into each tool's global config.

Parsing is tree-sitter for Python, JavaScript, TypeScript and Swift. Token counting uses `tiktoken`'s `cl100k_base` when it is installed, otherwise a heuristic that stays within about 7% on source code.

## Install

```bash
pip install ctxmap-mcp          # the distribution name; the command is `ctxmap`
```

Run it without installing anything:

```bash
uvx --from ctxmap-mcp ctxmap serve --root /path/to/repo
```

From source:

```bash
git clone https://github.com/dbswhd/ctxmap
cd ctxmap
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[tokens,dev]"
```

Extras: `tokens` adds tiktoken, `rg` puts a ripgrep binary inside the virtualenv, `dev` adds pytest, `docs` adds Playwright for capturing the viewer. Python 3.11 or newer.

## Quick start

```bash
ctxmap map   --root ~/src/my-project                       # orientation, 1,200 tokens
ctxmap focus handle_payload --root ~/src/my-project        # one symbol, 1,800 tokens
ctxmap focus tiny_service/app.py --root ~/src/my-project   # a file: the file, or its key bodies when long
ctxmap find  "(TODO|FIXME)" --root ~/src/my-project        # search, grouped per symbol
ctxmap serve --root ~/src/my-project                       # MCP server on stdio
ctxmap ui    --root ~/src/my-project                       # graph viewer at :8765
ctxmap handoff --root ~/src/my-project                      # what moved since the last session's note
ctxmap handoff --set --stdin --root ~/src/my-project        # pause: write the note yourself
ctxmap handoff --brief --root ~/src/my-project              # two lines, for a SessionStart hook
ctxmap usage --sessions --root ~/src/my-project             # tokens per agent session
```

`map`, `focus` and `find` refresh the index incrementally before answering, so there is no separate indexing step to remember. `ctxmap index` exists for building the index without spending tokens, and `--full` rebuilds it from scratch.

When a multi-file trace leads to a text file without a symbol pack, `ctxmap focus deploy/service.yml:20-35` previews those lines and the file's Git diff within the same token budget. A plain path previews the opening lines. The fallback accepts tracked and non-ignored untracked UTF-8 files. It skips binary files, dotenv files, symlinks and paths outside the repository. Read a single config or document directly.

| Option | Meaning |
| --- | --- |
| `--root` | repository root (default `.`) |
| `--budget` | token budget: 1,200 for `map`, 1,800 for `focus` and `find` |
| `--max-callers` / `--max-callees` | how many neighbours come as snippets (default 6) |
| `--relations` | symbol caller/test locations and callee names only (256 tokens by default, MCP `relations: true`) |
| `--show-hidden` | list unverified name-only caller candidates separately in `focus` (MCP `show_hidden: true`, off by default) |
| `--max-symbols` | how many matching symbols `find` expands (default 3) |
| `--backend` | `find` search backend: `auto` / `rg` / `git` / `python` |
| `-i` | `find` case-insensitive even when the pattern has capitals |
| `--full` | rebuild the index from scratch |
| `--json` | structured output: text, token count, what was trimmed, index counters |

Use `ctxmap focus focus_payload --relations` for locations. This mode skips source snippets and Git history. If the requested locations are present, a dropped optional section needs no retry. Regular `focus` keeps its 1,800-token default and skips Git history when there is too little room for an entry.

Each request checks Git membership and file metadata. `map` and the Python search backend share the listing from the index refresh within that request. Byte-identical Git output reuses the last decoded paths. MCP also reuses path classification when the root and file list match. See the [Django measurements and reproduction steps](docs/benchmark.md#git-listing-comparison).

**Experimental, off by default:** `ctxmap serve --git-status` lets repeated MCP `focus` requests on the same repository build the file list from the HEAD commit's tree plus `git status`. File stat and index checks are unchanged. Staged and conflicted entries are applied to that list, and a new untracked directory is listed on its own. Sparse checkouts, linked worktrees, subdirectory roots, unknown status records and any Git error use `git ls-files` as before. It changes no Git configuration and starts no daemon. It only helps when your own `core.untrackedCache` is already warm; see the [measurements](docs/benchmark.md#git-status-listing) before turning it on.

`CTXMAP_TOKENIZER=chars` skips the tiktoken import (about 0.3 s) and uses the heuristic. `CTXMAP_NO_LOG=1` stops writing the usage log.

## Reading files and command output

```sh
ctxmap read ctxmap/cli.py --query cmd_index --budget 1500
ctxmap focus cmd_index --relations
ctxmap read ctxmap/cli.py --lines 165:190
git diff | ctxmap inspect
ctxmap inspect build.log --budget 1200
```

Both commands pass UTF-8 text through unchanged within the estimated token budget (default 2,000, minimum 128). Longer results show numbered excerpts and an omission count. No index or model call is required.

- `read` prioritizes declarations and headings. `--query` boosts case-insensitive substring matches and enclosing scopes, and the first line of an excerpt says where they are (`3 matches: 40-72 run, 91 in main`) or `no match`, so it survives `| head`. If the whole phrase is absent, its words (split on spaces or `|`) are matched separately and reported as `word matches`. `--lines START:END` returns the exact inclusive 1-based range without a budget.
- A long code preview suggests a runnable caller/test lookup when it can identify a single declaration in the file. It tries an exact name, a partial name, then the declaration enclosing the text match. Without a query it suggests a sole top-level declaration. Run from the repository root or pass `--root`.
- Read `focus --relations` directly for locations. When saving plain text with `focus --relations > report.txt`, a one-line notice on a terminal or piped stderr shows the first visible caller and test. JSON, piped stdout and merged file output stay unchanged.
- `inspect` groups repeated lines, prioritizes diagnostics, and shows per-file Git diff counts and hunk locations. It flags incomplete diagnostic groups. Long piped inputs remain in a private temporary file for retrieval. Remove it when finished or pass an existing file to avoid making a copy.
- A compressed `inspect` header shows Git diff counts, distinct diagnostic candidates and the first candidate line. Standard Git patch hunks are excluded from runtime diagnostics. The recovery command takes priority when space is tight. Zero candidates do not prove success. Check the original when the header says `diagnostic groups incomplete`.
- Pass the actual exit status (0–255) with `--exit-code N` to print it even for short or empty output and return that status. For example, use `rc=0; make test >build.log 2>&1 || rc=$?; ctxmap inspect build.log --exit-code "$rc"`.
- Use `set -o pipefail` when the upstream exit status matters. See the [offline replay](docs/agent_ab/preview-replay.md).

## Session handoff

Long sessions are where the money goes: in one measured Claude Code workflow, sessions over 150k tokens were 35% of the requests and 89% of the context tokens. `ctxmap handoff` makes ending a session cheap, and starting the next one honest.

The note is `docs/HANDOFF.md` in the repository, not a row in the index: it is committed next to the work it describes, so review sees what a session claimed and what happened after. Seven sections, empty ones kept as prompts:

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

`ctxmap handoff` reports the drift and always keeps its last line:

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

- **stale** counts everything the baseline commit no longer describes: commits after it, staged and unstaged edits, and untracked files. `git diff <commit>` alone cannot see an untracked file, so `git status --porcelain` is merged in.
- **gone** / **new** compare the note's own `건드린 파일` list against the tree. A gone path gets one "did you mean" candidate from the same directory (`difflib`, 0.6).
- The **check** line is the point of the feature: if the next step names a file or symbol that already exists in the changed set, the previous session may have finished it without saying so.
- The note file itself and `.cache/ctxmap/` are excluded from all three lists — otherwise the note would report itself as work in progress forever.
- `--check` prints one line and exits 1 when the note is stale (pre-commit, CI); outside a repository it exits 0. `--json` gives the same as data. Output is capped at 12 lines unless `--full`.

The baseline commit lives in `.cache/ctxmap/index.db`'s `meta` table *and* in the note's first comment. The index is a rebuildable cache, so the note is the durable copy: delete `.cache/ctxmap/` and the next run reads the commit back out of the file.

### Writing: the agent does it

```bash
ctxmap handoff --set --stdin < note.md      # sections given replace, the rest stay
```

Over MCP, `handoff_write` does the same. Nothing writes the note for the agent: the old `--auto` scraped the last user message into `목표`, which made "hi" or "go on" the goal, and another session in the same folder overwrote the note on its own turn. Only the agent that did the work knows the goal and the next step.

### `--brief`: what a SessionStart hook injects

Two lines, no file names, about 35 tokens — above 120 is a test failure, and with no note the output is empty rather than a "nothing here" line:

```
HANDOFF 482e5b6 2026-12-12T03:33 · 다음: ctxmap/handoff.py에 --auto 골격 추가 · 이미 있음 1
변경 2 · 없어짐 1 · 새 파일 0  (자세히: ctxmap handoff)
```

The names are one command away: injecting the whole note is noise, and an agent that knows the note exists can read it.

### `hook`: one SessionStart line

```bash
ctxmap hook session-start                        # Claude Code (stdin JSON)
ctxmap hook session-start --agent antigravity    # Antigravity: {"injectSteps": [...]}
```

The hook runs in every folder an agent opens, home directory included, so it only reads: it prints the brief only where `docs/HANDOFF.md` exists, updates `.cache/ctxmap/session` (`{id, agent, started}`, which `usage --sessions` groups by) only where `.cache/ctxmap/` already exists, and creates no file anywhere else. The payload's `cwd` is pulled up to the repository root. It always exits 0.

`ctxmap hook stop` is a no-op kept so the Stop / PreCompact / Codex `notify` entries an older version installed do not fail every turn; running `hook install` again removes them.

### `hook install`: writing those entries once

```bash
ctxmap hook install                            # only the agents already installed (~/.claude, ~/.gemini)
ctxmap hook install --agent claude --dry-run   # show the paths and keys that would change, write nothing
ctxmap hook uninstall                          # take the ctxmap entries back out; every other hook stays
```

A merge, not a rewrite: unrelated keys, hooks and comments survive, every changed file is backed up as `<name>.bak.<timestamp>` and replaced atomically. The Stop / PreCompact entries and the Codex `notify` (only when it is ctxmap's) an older version wrote are removed by both install and uninstall.

## How it is put together

```mermaid
flowchart LR
    LS["git ls-files<br/>tracked + untracked<br/>.gitignore honoured"] --> TS["tree-sitter<br/>Python · JS · TS"]
    LS -->|"mtime_ns + size"| INC["incremental check"]
    INC --> TS
    TS --> DB[(".cache/ctxmap/index.db<br/>files · symbols · edges")]
    DB --> MAP["map<br/>1,200 tok"]
    DB --> FO["focus<br/>1,800 tok"]
    DB --> FI["find<br/>1,800 tok"]
    DB --> SV["serve<br/>MCP · stdio"]
    DB --> UI["ui<br/>read-only"]
    RG["ripgrep → git grep → python"] --> FI
    FI -. "which symbol owns the line" .-> DB
    MAP --> OUT["one context pack<br/>for the agent"]
    FO --> OUT
    FI --> OUT
```

The index is a set of tables, not a server:

```sql
files(path, mtime_ns, size, lang)
symbols(id, file, name, qualname, kind, start_line, end_line, sig)   -- module | function | class | method
edges(src_id, dst_name, kind, line, member)                           -- calls | imports | inherits | tests
alias_calls(src_id, dst_name, dst_module, line, kind)                  -- explicit import bindings (calls | imports)
meta(key, value)                                                      -- entry points, counter cache
```

Every file gets one `module` symbol, which is the source of module-level calls and imports. Ordinary edges resolve by name and report competing definitions. When an explicit Python or relative ES named import alias resolves to one local definition, the caller pack labels that call `[import alias]`. A module alias also carries attribute calls: `import pkg.sub as m` and `from pkg import sub as m` link `m.fn()` to `fn` in `pkg/sub.py` when that file exists. A Python `from X import a` also records where `a` was taken from, so an import that lands on a re-export is followed one hop at a time: `pkg/__init__.py` saying `from .sub import fn` links `from pkg import fn as f; f()` to `fn` in `pkg/sub.py` (three hops at most, and no link when two modules export the same name). SQLite journals index writes so concurrent readers see a consistent snapshot. When SQLite confirms corruption, ctxmap can rebuild the index independently of the usage log.

## What a pack looks like

`ctxmap map` on a small demo service (`samples/01-map.txt`):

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

`ctxmap focus handle` on the same service (`samples/02-focus.txt`, cut here):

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

Callers include the call site. Tests can reach the symbol directly or through other callers. A `locations` label means only names and locations fit. Tiny budgets may leave only `trimmed: …` or `…`. JSON keeps the full list in `trimmed`.

## Measured

Run on this repository on 2026-12-11 (29 files, 330 symbols, 2,812 edges). Reproduce with `.venv/bin/python bench.py . --target focus_payload --target update --target fit`.

| | Value |
| --- | --- |
| Index size | 396 KiB |
| First full index | 0.9 s wall (0.46 s engine, 0.25 s parsing) |
| Check when nothing changed | **27 ms** engine |
| `focus focus_payload` | 1,829 tok vs 19,719 tok in the 7 related files (90.7% less) |
| `focus update` | 1,637 tok vs 37,336 tok in 15 files (95.6% less) |
| `focus fit` | 1,487 tok vs 26,543 tok in 12 files (94.4% less) |
| `map` | 578 tok for the whole repository |

The historical comparison above counts the definition file and every file with a same-name call or test edge, including hidden candidates. The percentages describe savings against reading those files in full.

Run `.venv/bin/python bench.py --quality` for the [retrieval benchmark](docs/benchmark.md). Three fixed tasks compare `focus` with `rg` plus local line reads on caller precision and recall, test recall, exact answers, output tokens including follow-ups, and p95 latency. A separate edit score runs a scripted keyword-only migration at retrieved sites and checks the fixture tests.

Same repository, same questions, shell route against ctxmap:

| Question | `rg` + reading files | `ctxmap` |
| --- | --- | --- |
| Where is `focus_payload` built, and who calls it? | 5 tool calls, 17,136 tok | 1 call, 1,896 tok |
| Where is a token budget read? | 5 tool calls, 23,035 tok | 1 call, 1,945 tok |

The shell column is one `rg` plus the definition file and its three nearest callers read whole — fewer files than the grep hits actually point at. The `ctxmap` column is one CLI run with the default budget. Wall time is not the point: the shell route took about 80 ms against 430 ms, because every fresh CLI process pays the tiktoken import. The difference is four fewer round trips and roughly an order of magnitude fewer tokens.

## MCP

**Tool definitions load on demand in the client, not the server.** `tools/list` always returns every tool. Claude Code defers MCP tools by default ([tool search](https://code.claude.com/docs/en/mcp#scale-with-mcp-tool-search)), so there is nothing to configure; keep `ENABLE_TOOL_SEARCH` unset or `true` and do not set `alwaysLoad` on this server. See [what each client sends](docs/compact-output.md#도구-정의-로딩) for Codex and the sizes.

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

`initialize`, `tools/list` and `tools/call` are the only methods implemented, which is enough for Claude Desktop, Cursor and other stdio clients. Five tools: `ctxmap_map` (root, budget), `ctxmap_focus` (target, root, detail, budget, relations, show_hidden), `ctxmap_find` (pattern, root, detail, budget), and the handoff pair — `handoff_read` (root) returns the note plus what changed since it was written, `handoff_write` (root, goal, done, next_step, files, decided, open_items, forbid) writes it. A section you leave out keeps what the last session wrote, so an agent that only has two things to say about `다음 한 수` does not wipe the other five. The `initialize` response carries a short `instructions` paragraph, because that is where an agent decides what to reach for: which questions belong to ctxmap, which ones `rg` and `Read` already answer, and that a body ctxmap returned once should not be opened again.

Over MCP, `find` and symbol `focus` answer with **locations first**. `find` returns about 300 tokens: path, line, owning symbol and the matching line, plus how many hits, symbols and files were left out. Symbol `focus` returns the definition, caller and test locations and callee names. Only `detail: true` returns the full pack (source, caller and test snippets, history; 1,800 tokens). `budget` is a token cap and nothing else: it can shrink the short answer, never grow it. File and `path:start-end` targets and `relations: true` answer as before, and the CLI is unchanged. [What this saves on logged calls, and what it leaves out](docs/compact-output.md).

If you use the CLI without MCP, the same hint works in `CLAUDE.md`, `AGENTS.md` or `GEMINI.md`:

```md
Follow the local tool policy. By default, `ctxmap` is optional. Once you know a symbol in a `.py`, `.js`, `.ts`, `.tsx` or `.swift` file,
consider `ctxmap_focus` before running more searches for callers, tests or downstream impact.
Pass the repository root as `root`. Use `ctxmap_map` for an unfamiliar repo or `ctxmap_find` to search.
Pick only what you need. The CLI equivalents are `ctxmap map`, `ctxmap focus` and `ctxmap find`.
Keep `rg` and `Read` for the smaller jobs: `rg` to locate plain text, docs or a path, `Read` or `sed -n` for one small
file or a single function whose place you already know.
Never read a body twice: what `ctxmap_focus` or `ctxmap_find` already returned is read, so do not reopen it with `Read`,
`sed` or `grep`.
```

Default MCP symbol focus lists direct test calls. A location like `file.py:12,19` identifies two call sites in one function. Use `relations=true` for related test candidates or `detail=true` for source and context.

## The viewer

```bash
ctxmap ui --root .                      # opens http://127.0.0.1:8765/ and serves until Ctrl-C
ctxmap ui --root . --port 9000 --no-open
ctxmap ui --root . --host 0.0.0.0       # reachable from another machine on the same network
```

![Selected symbol with its call graph and included source](docs/preview-spotlight.png)

The right-hand side is what the agent gets. With nothing selected it shows the `ctxmap map` pack (1,200-token budget); a click on a node shows that symbol's `ctxmap focus` pack (1,800 tokens; a module node gives the file's pack). It shows how many tokens went in, each section's tokens and whether it fit or was dropped past the budget, and a kept section opens to its text. When a name has several definitions and calling it by name would pick a different one, the panel says so.

The viewer only reads. `.cache/ctxmap/index.db` is opened with `mode=ro` — a missing index is not created and a missing `.cache/ctxmap/` directory is not made — and the viewer's `git` calls run with `GIT_OPTIONAL_LOCKS=0` so they cannot touch the git index. Packs are built from the current index without re-indexing. A read that fails leaves an empty screen instead of a repair.

The graph takes hub symbols and files you are editing as seeds, then grows to 180 nodes. Larger nodes have more connections. Hollow circles mark modules and blue outlines mark files being edited. Select a symbol to highlight its callers, callees and tests in blue. Use the wheel or zoom controls to change scale and double-click to fit the graph.

**팩 복사** copies the pack text. The bar shows tokens used against the budget. The code minimap shows included lines in blue and omitted lines in grey, up to the first 2,048 lines. Click or drag to navigate the included source. When the pack is trimmed, the bottom action retries with a larger budget, up to 14,400 tokens.

Typing in the search box dims everything that does not match, `Enter` / `Shift+Enter` step through the matches by degree, and `Esc` drops the selection and returns the panel to the map pack. Labels are drawn after every node so a node never covers a name, a crowded label loses to a hub, and hovering one shows its `file:line`. Edges are drawn from names, so a name that cannot be found in the same file is only linked inside the same language family: Python's `dict.get()` never connects to a JavaScript `get`. Four HTTP routes exist — `/`, `/api/repos`, `/api/graph?repo=<name>`, `/api/pack?repo=<name>[&target=<symbol>]` — and anything else is a 404. `ctxmap ui` imports `http.server` only when it runs, so the other subcommands never load it.

## What is not indexed

Source in a language with no parser (Go, Rust, Kotlin, ...) gets one `## Not indexed (no parser)` line in `map` with its file counts, so a Go service does not read as its Python client. Committed third-party code (`*.min.js`, anything under `vendor/` or `third_party/`) is skipped. `.cache/ctxmap/` carries its own one-line `*` `.gitignore`, so it stays out of `git status` without touching the repository's file. It sits under `.cache/` so tools that sweep caches — Orca's worktree delete dialog among them — treat it as rebuildable; an older `.ctxmap/` is moved there the first time ctxmap opens the repository.

Calls into the standard library make no edge: a call on a name a standard-library import bound (`Path(p).resolve()`, `datetime.now()`), and a Path / file / logging method name (`resolve`, `read`, `close`, `send`, ...) called on anything but `self`/`this`. The price is that `store.read()` on a repo class with a `read` method is dropped too.

## Limits, on purpose

- **Names, not types.** `self.x()` and `obj.x()` are resolved by name. When several definitions share a name, the pack lists the alternatives as `[also matched]` and picks by import, language and file. A method call (`obj.x()`, not `module.x()`) only reaches methods: the caller's own class first in its file, and no edge at all when classes in other files both define `x`. Built-in container and string methods (`d.get()`, `items`, `append`, `join`, JS `map`, `push`, …) called on anything but `self`/`this` or an imported module are not recorded, so they never pile onto a class that happens to define `get`. Dynamic dispatch is missed.
- **Python, JavaScript, TypeScript and Swift.** Other languages are not indexed; `map` counts their files in one line.
- **Swift is coarser.** Files of one target see each other without an import, so the import check that drops same-named calls elsewhere cannot help: the whole repository counts as one module. SwiftUI modifiers, Foundation / collection methods and framework receivers (`context.fetch`, `FileManager…`) are not recorded; `Type.method()` picks that type's method; any other `x.method()` reaches a method only when one class defines it. An `extension` adds its members to the type it extends. A Xcode index (SourceKit) would resolve receivers exactly, at the cost of a build.
- **Untracked files split.** New files are indexed immediately, but `find --backend git` searches only tracked files; `rg` and `python` backends include them.
- **The index is a cache, not a database.** Speed was chosen over durability; a damaged index is rebuilt, and `usage.jsonl` is kept separately so history survives a rebuild.
- **A tight budget drops sections.** A symbol pack can keep caller and test locations while trimming source. A file pack can still lose callers. Check the JSON `trimmed` list for details.
- **`find` needs a regular expression.** Smart-case applies; patterns without metacharacters pass through, and `&`, `(` and friends must be escaped.
- **Utility filter is name-based too.** A real domain function that lives in `config.py`, or a method named `get` or `request`, can lose its body in a downstream list; the definition line stays and the slot goes to the next candidate.

## Development

```bash
.venv/bin/python -m pytest tests -q          # 202 tests
.venv/bin/python bench.py .                  # the numbers above
python samples/make_samples.py               # regenerate samples/ from a throwaway demo project
python -m playwright install chromium
python docs/make_preview.py --root .         # regenerate the two images above
```

**최근 커밋** (the header button) lists what HEAD changed against its first parent: each changed, added, removed or renamed function with `file:line`. Picking one selects its node, spotlights it, and lists its callers and related tests above the focus pack; a second press returns to the map. It only reads git and the index (no fetch, no re-index). Which lines changed comes from git; callers and tests are name-based guesses, and an empty list does not mean nothing is affected. A symbol is left unlinked, with the reason shown, when the file differs from HEAD or from the index, the language is not supported, or the symbol was removed or renamed. With a `github.com` origin that already holds the commit, locations link to that fixed SHA. It is served by the existing routes (`/api/pack?...&view=changes`, `/api/graph?...&pin=<ids>`), so a front end that relays them needs no change.

The preview script captures the local viewer with the map and selected symbol open. Check the displayed code and paths before sharing the images.

```
ctxmap/
  ctxmap/cli.py           argparse: map / focus / find / index / stats / serve / ui
  ctxmap/store.py         schema, incremental update, tests edges, counter cache
  ctxmap/langs.py         tree-sitter extraction for Python, JS, TS and Swift
  ctxmap/query.py         map and focus payloads, symbol resolution, noise and utility filters
  ctxmap/find.py          ripgrep / git grep / python search, grouping and ranking
  ctxmap/render.py        token counting and budget trimming
  ctxmap/gitx.py          git log and status, lock-free
  ctxmap/usage.py         .cache/ctxmap/usage.jsonl, append-only, plus .cache/ctxmap/session
  ctxmap/handoff.py       docs/HANDOFF.md: write, read, drift, --brief
  ctxmap/hooks.py         hook session-start, install/uninstall of the global config entries
  ctxmap/mcp_server.py    MCP over stdio
  ctxmap/ui.py            read-only HTTP viewer
  ctxmap/ui_static/       viewer assets, packaged with the module
  tests/                  pytest, 202 tests
  samples/                real output from a demo project, plus the script that makes it
  docs/                   preview images and the script that draws them
  bench.py                measurement script
```

## License

MIT © 2026 Yunjong Jang. See [LICENSE](LICENSE).
