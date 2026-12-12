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

- **focus** reads the rendered Callers and Tests headings and entries at a
  256-token budget. If trimmed, it retries at 1,800 and grades the final
  response. Both responses count toward cost.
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
  follow-ups. The focus path uses an open connection, an existing index and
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
