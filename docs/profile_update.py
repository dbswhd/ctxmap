"""Where one incremental update spends its time. Edits and then restores a disposable checkout.

    python docs/profile_update.py <directory with the ctxmap package> <git checkout of Django>
"""
import collections
import sqlite3
import statistics
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from ctxmap import langs, store  # noqa: E402

spent = collections.defaultdict(float)


def timed(label, function):
    def run(*args, **kwargs):
        start = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            spent[label] += (time.perf_counter() - start) * 1000
    return run


class Connection(sqlite3.Connection):
    commit = timed("commit", sqlite3.Connection.commit)


store.tracked_files = timed("list files", store.tracked_files)
store._link_tests = timed("test links", store._link_tests)
if hasattr(store, "_relink_tests"):
    store._relink_tests = timed("test links", store._relink_tests)
store.recount = timed("counts", store.recount)
langs.extract = timed("parse", langs.extract)
connect = sqlite3.connect
sqlite3.connect = lambda *args, **kwargs: connect(*args, factory=Connection, **kwargs)

root = Path(sys.argv[2]).resolve()
saved = root / "django/utils/version.py"
original = saved.read_bytes()
added = []
conn = store.connect(root)
store.update(root, conn)
try:
    for scenario in ("clean", "save", "new file"):
        samples = collections.defaultdict(list)
        for step in range(10):
            if scenario == "save":
                saved.write_bytes(original + b"#\n" * (step + 1))
            elif scenario == "new file":
                added.append(root / f"django/utils/profile_new_{step}.py")
                added[-1].write_text(f"def profile_{step}(): pass\n")
            spent.clear()
            start = time.perf_counter()
            store.update(root, conn)
            total = (time.perf_counter() - start) * 1000
            for label in ("list files", "parse", "test links", "counts", "commit"):
                samples[label].append(spent[label])
            samples["other"].append(total - sum(spent.values()))
            samples["total"].append(total)
        print(scenario, {label: round(statistics.median(times), 1) for label, times in samples.items()})
finally:
    saved.write_bytes(original)
    for path in added:
        path.unlink(missing_ok=True)
    store.update(root, conn)
    conn.close()
    subprocess.run(["git", "-C", str(root), "status", "--short"])
