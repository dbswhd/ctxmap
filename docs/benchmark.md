# Measuring retrieval quality and cost

Run `.venv/bin/python bench.py --quality` with Git and ripgrep on PATH.
It creates a temporary Git repository, prints JSON and overwrites the
git-ignored `bench-results.json`. No model or network is involved.

Each task asks for all direct production callers of a named function and
all tests reaching it in one to three calls. The Python sources and expected
sets live in `bench.py` as `FIXTURE` and `GOLD`. Both strategies start with
the same bare name.

| Target | Direct production caller | Tests, without the test_ prefix |
| --- | --- | --- |
| discount | shop/prices.py, subtotal | discount, subtotal, checkout |
| subtotal | shop/orders.py, checkout | subtotal, checkout |
| double | shop/orders.py, pair | pair |

The second task includes an unrelated definition in `other.py`. The third
uses a relative import with an alias. These tiny examples exercise specific
failure modes and do not estimate performance across real projects.

- **focus** requests `--relations` with a 256-token budget. Only an omitted
  or truncated Callers or Tests section triggers a retry at 1,800. Losing
  callees alone never triggers one. The last response is graded. All
  responses count toward cost. The decision uses section metadata, never
  the answer key.
- **rg** searches whole words, follows explicit import aliases and searches
  caller names up to three hops. Each matching call gets a two-line read
  covering its function header and call. This relies on the fixture layout.
  The strategy retains same-name matches without resolving modules.
- **Scoring** compares sets of file and function names. Caller precision
  divides correct callers by returned callers (zero if empty). Caller and
  test recall divide correct results by expected results. Task success
  requires both sets to match exactly. It measures retrieval only. Summary
  scores average the three tasks equally.
- **Edit success** (`edit_success`) runs a deterministic migration in a fresh
  copy of the built-in fixture. It makes the target's price argument
  keyword-only, then updates calls inside the returned functions and tests.
  The driver knows the fixture layout and alias spelling. All tests must
  pass and the unrelated positional-only subtotal must still work. This tests
  the effect of missed sites and false positives under a fixed edit policy.
  It does not measure an LLM's ability to produce a patch.
- **Cost** sums output tokens for one pass across the three tasks, including
  all follow-ups, using the reported tokenizer. Inputs and protocol overhead
  are excluded. Scores and token counts use the first pass. Wall-clock p95
  uses nearest rank across 30 task runs per method (10 per target), including
  follow-ups. The focus path uses an open connection, an existing index, a shared path cache and
  an incremental check per query. The rg path includes subprocess startup and
  local reads. Both include result extraction. Setup, scoring and migration runs are excluded.
  Timing, temporary paths and index status text can vary between runs.

## Repository measurements

`.venv/bin/python bench.py . --target fit` measures full reindexing,
no-change checks and a separate whole-file comparison. Its `saving_pct`
denominator sums tokens in the definition file and every distinct file
with a call or test edge to the same name. This includes unrelated or hidden
matches and may omit other context such as callees. It cannot predict
savings over selective searches. Use `--quality` for the latter comparison.

## Django 5.2.1

On 2026-12-12, a local macOS run used [Django 5.2.1](https://github.com/django/django/tree/bc833e8883db4a333a6485d91637b78c85e2b13b)
at depth 1. The index contained 2,865 files, 40,854 symbols and 240,743
edges. The initial build took 8.11 seconds and is excluded below. The
baseline was ctxmap `5ff9bae`.

| Method | Median ms | P95 ms | Mean output tokens | Exact caller sets |
| --- | ---: | ---: | ---: | ---: |
| Baseline MCP focus | 414.29 | 1,564.51 | 1,229 | 40/40 |
| Updated MCP focus | 188.30 | 328.92 | 1,229 | 40/40 |
| Updated MCP focus with relations | 167.90 | 487.73 | 159 | 40/40 |
| rg raw matches | 43.84 | 203.22 | 81.2 | coverage only |

Each method ran ten rounds of four queries in randomized order. The
targets were `smart_split`, `unescape_string_literal`, `escapejs` and `flatatt`.
These are four distinct, low-fanout Python functions with seven direct
production call sites in total. The script checks exact file and line sets
from the Callers section. It does not grade test selection or callees.
All 40 raw rg responses included the expected lines along with other
matches such as definitions and doctests. The rg run only searches Python
files under django/. No interpretation, follow-up reads or test discovery
is charged to rg.

Both MCP processes use the same prebuilt index with an unchanged checkout.
Timing includes stdio, incremental checks and rendering. Server startup,
warmup, scoring and external token counting are excluded. The two updated
modes share one process. Tokens count just the returned text with cl100k_base.
P95 uses nearest rank. The relations mode reduced mean output by 87% and
median time by 59% against baseline. Its P95 was higher than updated full
focus in this sample. Host load, Git file enumeration and filesystem latency
can dominate the tail. These measurements do not establish an advantage
over raw searches or predict other workloads.

From the ctxmap checkout with its dependencies, tiktoken, git and rg installed:

```sh
work=$(mktemp -d)
git clone --depth 1 --branch 5.2.1 https://github.com/django/django.git "$work/django"
mkdir "$work/baseline"
git archive 5ff9bae | tar -x -C "$work/baseline"
.venv/bin/python docs/bench_django.py "$work/django" "$work/baseline" --rounds 10
```

## Git listing comparison

Use the same Django checkout as above. The baseline here is `5ef00c1`,
which already supports relations. Start in a fresh shell at the ctxmap root:

```sh
work=$(mktemp -d)
git clone --depth 1 --branch 5.2.1 https://github.com/django/django.git "$work/django"
mkdir "$work/baseline"
git archive 5ef00c1 | tar -x -C "$work/baseline"
.venv/bin/python docs/bench_django.py "$work/django" "$work/baseline" --listing --rounds 20
```

Each randomized round makes one map request and four relations requests
per version over MCP stdio. Both servers use the same unchanged checkout
and prebuilt index. Map bodies must agree after excluding the timing footer.
Relations use the same seven direct production call sites as above.
The regular-expression search and full focus runs are separate from this
comparison. The measurements include Git and filesystem work on every
request. They exclude process startup and warmup.

Local macOS measurements on 2026-12-12 used Django 5.2.1. Two runs at
different times are shown separately because wall-clock latency varied.
Compare versions within a run. All times are milliseconds.

| Run | Request | Samples per version | Median before | Median after | P95 before | P95 after |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | map | 20 | 1536.58 | 1267.10 | 3612.86 | 3584.82 |
| 1 | relations | 80 | 250.03 | 251.98 | 734.18 | 656.74 |
| 2 | map | 20 | 734.72 | 624.21 | 1013.86 | 1026.66 |
| 2 | relations | 80 | 114.17 | 114.34 | 214.67 | 204.70 |

All map bodies matched and all caller sets were correct. The map and
Python search paths now issue one full Git listing per request instead of
two. Relations already issued one. Its median was essentially unchanged
and remained above 50 ms. Map P95 did not consistently improve. A separate
Git trace showed 3,251 directories visited to discover untracked files.
We kept that check on every request to reflect new files and ignore rules.

## Git status listing

Measured before [incremental index updates](#incremental-index-update), which also
removed the fallback for staged entries and new untracked directories.

`ctxmap serve --git-status` (see [the design](change-detection.md)) against
main `3696fed`, over MCP stdio with long-lived servers. The script makes one
private clone of the Django checkout per version and applies the same edit to
both before each pair of requests, so neither server parses the other's work.
The checkout you pass in is not modified.

```sh
mkdir "$work/baseline-3696fed"
git archive 3696fed | tar -x -C "$work/baseline-3696fed"
.venv/bin/python docs/bench_django.py "$work/django" "$work/baseline-3696fed" \
  --git-status --rounds 10      # --only save --only mixed to run a subset
```

Scenarios, one edit per request:

- **clean**: no edit. **save**: append a comment to one of four tracked files.
- **new_file**: one more untracked file in an existing directory.
- **new_dir**: one more untracked directory, kept. **staged**: save and `git add`.
- **commit**: an empty commit, so every request reads the new commit's tree.
- **mixed**: repeating cycle of ten edits: save, save, save, new file, save,
  save and stage, save, new directory, unstage all, delete the directories.

Cache states: `off` is `core.untrackedCache=false`; `enabled` sets it without
ever writing the cache; `primed` writes it with three plain `git status` runs
before the scenario. Nothing refreshes it afterwards, because the server uses
`--no-optional-locks`. `git add` in the edits does rewrite the index.

**first** is the request right after the edit, including re-indexing.
**repeat** is the same request again: nothing new to parse, tree still dirty.
Times are median / P95 in ms over 40 pairs per scenario, relations mode unless
marked. Fallback counts the new server's first requests that ran `ls-files`.
Tokens are the mean returned text, before / after.

| Scenario | Cache | first before | first after | repeat before | repeat after | Fallback | Tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| clean | off | 134 / 264 | 136 / 250 | 117 / 199 | 130 / 205 | 0/40 | 159 / 159 |
| clean | enabled | 130 / 239 | 129 / 305 | 113 / 173 | 117 / 190 | 0/40 | 159 / 159 |
| clean | primed | 109 / 216 | 48 / 145 | 104 / 171 | 47 / 79 | 0/40 | 159 / 159 |
| clean, full focus | primed | 151 / 299 | 83 / 251 | 135 / 214 | 73 / 134 | 0/40 | 1228 / 1227 |
| save | off | 1156 / 1780 | 1116 / 1854 | 124 / 168 | 135 / 186 | 0/40 | 159 / 159 |
| save | primed | 1291 / 2402 | 1280 / 1956 | 134 / 177 | 55 / 130 | 0/40 | 159 / 159 |
| new_file | off | 1357 / 3398 | 1429 / 2087 | 141 / 243 | 141 / 183 | 0/40 | 159 / 159 |
| new_file | primed | 1977 / 5787 | 1798 / 5101 | 181 / 256 | 83 / 180 | 0/40 | 159 / 159 |
| new_dir | off | 1471 / 2110 | 1594 / 2653 | 139 / 188 | 246 / 316 | 40/40 | 159 / 159 |
| new_dir | primed | 1544 / 2311 | 1604 / 2732 | 161 / 214 | 186 / 301 | 40/40 | 159 / 159 |
| staged | off | 1856 / 3352 | 2157 / 3729 | 189 / 375 | 335 / 523 | 40/40 | 159 / 159 |
| staged | primed | 1400 / 3269 | 1501 / 2572 | 142 / 255 | 170 / 249 | 40/40 | 159 / 159 |
| mixed | off | 1008 / 1679 | 1072 / 1522 | 108 / 156 | 148 / 214 | 16/40 | 159 / 159 |
| mixed | primed | 1033 / 1494 | 990 / 1380 | 108 / 163 | 75 / 170 | 16/40 | 159 / 159 |
| commit | off | 106 / 134 | 130 / 159 | 102 / 131 | 108 / 135 | 0/40 | 159 / 159 |
| commit | primed | 106 / 134 | 66 / 101 | 102 / 125 | 45 / 71 | 0/40 | 159 / 159 |

Correctness: in all 640 steps the two servers returned the same text (after
removing the timing footer and each clone's path), and all 1,280 graded
responses had the exact caller sets. After each step the status listing also
equalled `ls-files`, in order, in all 640 checks.

What this shows:

- With a warm untracked cache and nothing staged or newly nested, a request
  with nothing to re-index dropped from about 104-181 ms to 45-83 ms.
- The request that follows a save did not get reliably faster. It takes
  1-2 s, mostly outside file listing (it was as slow before), and the saving
  is lost in that.
- Without a warm cache there is no gain. A new untracked directory or a staged
  change makes every request run both commands: repeat medians were 16-77% slower.

So the flag stays **off by default**. It suits reading a repository that has a
warm untracked cache and rarely holds staged or new untracked directories.

Limits: one macOS host under load (load average 14-20, including Spotlight),
one repository, synthetic edits, Git 2.54.0, P95 is the 38th of 40 samples.
Both servers ran with `GIT_TRACE2` to count commands. Server startup, the
first listing for a root (always `ls-files`), network filesystems, fsmonitor,
clean filters such as LFS and an index left stale by a large checkout were not
measured. The 50 ms figure is a hope, not a bound: full focus and every P95
in the table's first-request columns are above it.

## Incremental index update

`c4bbf0c` against main `a7f8304`, measured 2026-12-13 on the same Django checkout
(Apple M2, 8 cores, macOS 27.3, Git 2.54.0).

### Where a save spent its time

One update in one process, median of 10, in ms, at load average 2-4:

| Edit | Version | list files | parse | test links | counts | commit | other | total |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| none | before | 80 | 0 | 0 | 0 | 0 | 31 | 111 |
| none | after | 80 | 0 | 0 | 0 | 0 | 31 | 111 |
| save | before | 82 | 1 | 912 | 7 | 50 | 34 | 1096 |
| save | after | 80 | 1 | 0 | 0 | 3 | 34 | 118 |
| new file | before | 84 | 0 | 852 | 7 | 44 | 32 | 1024 |
| new file | after | 82 | 0 | 0 | 0 | 1 | 34 | 117 |

Every change deleted and re-inserted all 67k `tests` edges. That, and the commit
of those rows, was the cost. Parsing was about 1 ms and the full counts about
7 ms. An update now rewrites the links of the changed test files, plus those of
names that gained their first or lost their last definition outside tests, and
adjusts the cached counts by what it deleted and inserted.

```sh
.venv/bin/python docs/profile_update.py <directory with a ctxmap package> <disposable Django checkout>
```

### MCP over stdio

Long-lived servers, both versions started with the same flags. `--edits` runs a
plain `serve`, `--git-status` adds that flag to **both**. Scenarios, cache states
and columns are those of [Git status listing](#git-status-listing). Fallback now
counts both versions, before / after.

```sh
mkdir "$work/baseline-a7f8304"
git archive a7f8304 | tar -x -C "$work/baseline-a7f8304"
.venv/bin/python docs/bench_django.py "$work/django" "$work/baseline-a7f8304" --edits --rounds 10
.venv/bin/python docs/bench_django.py "$work/django" "$work/baseline-a7f8304" --git-status --rounds 10
```

Default `serve` (load average mostly 2-10). Every request lists with `ls-files`,
so Fallback is 40 for both.

| Scenario | Cache | first before | first after | repeat before | repeat after | Fallback | Tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| clean | off | 102 / 164 | 101 / 185 | 96 / 125 | 97 / 124 | 40 / 40 | 159 / 159 |
| clean | enabled | 105 / 157 | 100 / 153 | 97 / 141 | 96 / 123 | 40 / 40 | 159 / 159 |
| clean | primed | 112 / 194 | 105 / 177 | 96 / 134 | 96 / 122 | 40 / 40 | 159 / 159 |
| clean, full focus | primed | 134 / 206 | 121 / 192 | 117 / 169 | 117 / 179 | 40 / 40 | 1227 / 1226 |
| save | off | 1017 / 1115 | 106 / 161 | 100 / 154 | 96 / 133 | 40 / 40 | 159 / 159 |
| save | primed | 1039 / 1281 | 111 / 223 | 102 / 156 | 98 / 130 | 40 / 40 | 159 / 159 |
| new_file | off | 1067 / 1301 | 148 / 313 | 110 / 132 | 97 / 133 | 40 / 40 | 159 / 159 |
| new_file | primed | 1037 / 1087 | 127 / 158 | 100 / 134 | 97 / 125 | 40 / 40 | 159 / 159 |
| new_dir | off | 1036 / 1108 | 128 / 178 | 99 / 144 | 98 / 124 | 40 / 40 | 159 / 159 |
| new_dir | primed | 1075 / 1843 | 149 / 274 | 124 / 156 | 100 / 150 | 40 / 40 | 159 / 159 |
| staged | off | 1151 / 1949 | 143 / 438 | 124 / 156 | 105 / 137 | 40 / 40 | 159 / 159 |
| staged | primed | 1102 / 2276 | 120 / 520 | 106 / 158 | 105 / 138 | 40 / 40 | 159 / 159 |
| mixed | off | 1031 / 1255 | 109 / 192 | 99 / 135 | 97 / 127 | 40 / 40 | 159 / 159 |
| mixed | primed | 1097 / 8719 | 132 / 747 | 127 / 353 | 102 / 168 | 40 / 40 | 159 / 159 |
| commit | off | 101 / 131 | 100 / 131 | 97 / 123 | 98 / 129 | 40 / 40 | 159 / 159 |
| commit | primed | 111 / 165 | 104 / 156 | 99 / 139 | 99 / 133 | 40 / 40 | 159 / 159 |

`serve --git-status`:

| Scenario | Cache | first before | first after | repeat before | repeat after | Fallback | Tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| clean | off | 435 / 961 | 433 / 1100 | 330 / 545 | 329 / 560 | 0 / 0 | 159 / 159 |
| clean | enabled | 393 / 890 | 367 / 843 | 233 / 418 | 226 / 498 | 0 / 0 | 159 / 159 |
| clean | primed | 75 / 388 | 73 / 429 | 73 / 154 | 73 / 151 | 0 / 0 | 159 / 159 |
| clean, full focus | primed | 392 / 1220 | 377 / 906 | 225 / 576 | 194 / 957 | 0 / 0 | 1226 / 1225 |
| save | off | 4115 / 15009 | 471 / 1789 | 339 / 872 | 324 / 714 | 0 / 0 | 159 / 159 |
| save | primed | 3499 / 18260 | 238 / 920 | 101 / 300 | 80 / 235 | 0 / 0 | 159 / 159 |
| new_file | off | 1583 / 6487 | 228 / 655 | 176 / 464 | 157 / 445 | 0 / 0 | 159 / 159 |
| new_file | primed | 3689 / 12449 | 279 / 750 | 125 / 248 | 100 / 216 | 0 / 0 | 159 / 159 |
| new_dir | off | 1552 / 4398 | 243 / 637 | 293 / 700 | 169 / 438 | 40 / 0 | 159 / 159 |
| new_dir | primed | 1336 / 26832 | 127 / 806 | 168 / 2954 | 73 / 169 | 40 / 0 | 159 / 159 |
| staged | off | 2567 / 7145 | 301 / 869 | 267 / 754 | 130 / 291 | 40 / 0 | 159 / 159 |
| staged | primed | 1073 / 1157 | 51 / 98 | 131 / 168 | 44 / 69 | 40 / 0 | 159 / 159 |
| mixed | off | 1090 / 1419 | 133 / 352 | 131 / 220 | 112 / 146 | 16 / 0 | 159 / 159 |
| mixed | primed | 1030 / 1375 | 66 / 179 | 71 / 152 | 51 / 73 | 16 / 0 | 159 / 159 |
| commit | off | 128 / 159 | 126 / 158 | 102 / 129 | 102 / 130 | 0 / 0 | 159 / 159 |
| commit | primed | 65 / 114 | 65 / 95 | 44 / 69 | 44 / 69 | 0 / 0 | 159 / 159 |

The first ten rows of the second table ran at load average 10-60 and the run was
then interrupted; `staged`, `mixed` and `commit` were run later with `--only` at
a lower load. Compare before with after within a row. Rows and tables were not
measured under the same load.

Correctness: in all 1,280 steps both servers returned the same text, all 2,560
graded responses had the exact caller sets, the status listing equalled
`ls-files` in all 1,280 checks, and after each of the 32 scenarios the two index
databases held the same files, symbols, edges, aliases and counts. The baseline
relinks everything on each change, so equal rows mean the increment was right.

What this shows:

- Default `serve`: the request after a save or a new file fell from a 1.0-1.2 s
  median to 0.1-0.15 s. Requests with nothing to re-index did not change beyond noise.
- With `--git-status`, staged entries and new untracked directories no longer
  send a request back to the full listing (40 of 40 before, 0 after; 16 to 0 in
  `mixed`), and their repeat requests were 42-66% faster.
- P95 is not uniformly lower. In the `clean` rows, where there is nothing to
  re-index, first-request P95 moved between -26% and +14%, and one repeat P95
  (full focus, `--git-status`) rose from 576 to 957 ms under load. Several
  first-request P95 values stay above 300 ms.
- 50 ms is still not reached in general: listing and checking files alone takes
  about 110 ms on the default path.

Not measured: network filesystems, fsmonitor, LFS-style clean filters, a second
repository. A change that keeps a file's size and mtime, such as `chmod` alone,
is not detected by either version until a full rebuild. `--git-status` stays
**opt-in**: these runs compare it with itself, not with the default.
