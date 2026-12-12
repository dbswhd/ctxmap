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
