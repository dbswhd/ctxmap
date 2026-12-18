"""Replay saved tool responses in memory. No commands, file lookups or raw log exports."""
import json
from collections import Counter, defaultdict
from pathlib import Path

from ctxmap.inspect_output import inspect_lines, preview, template
from ctxmap.render import tokenizer_name
from . import claude_cost, codex_cost

size = codex_cost.size
# A fixed representative reference, independent of private paths and temp IDs.
REF = "/var/folders/xx/0123456789abcdef/T/ctxmap-abcdefgh.txt"


def replay():
    if tokenizer_name() != "tiktoken:cl100k_base":
        raise RuntimeError("requires cl100k_base")
    groups = defaultdict(Counter)

    def apply(engine, mode, body, path=REF, wrapped=False):
        if not body or "\0" in body:
            return
        stats = groups[engine + "_" + mode]
        stats["eligible"] += 1
        out = preview(body, mode=mode, path=path)
        if out == body:
            return
        before, after = size(body), size(out)
        assert before > 2000 >= after
        if wrapped:
            # Leave outer command metadata intact and count JSON escaping.
            before, after = (size(json.dumps(t, ensure_ascii=False)) for t in (body, out))
        stats.update(changed=1, before=before, after=after, saved=before-after)
        if mode == "inspect":
            lines = body.split("\n")
            keys = {template(lines[i]) for i in inspect_lines(lines)[2]}
            shown = {template(row.split(": ", 1)[1]) for row in out.split("\n")[1:] if ": " in row}
            if keys - shown:
                assert "diagnostic groups incomplete" in out.split("\n", 1)[0]
                stats.update(recoveries=1, recovery_tokens=before)
            stats.update(diagnostics=len(keys), retained=len(keys & shown),
                         with_errors=int(bool(keys)), any_retained=int(bool(keys & shown)))

    def codex(tool, texts):
        if tool not in {"mixed", "read", "search", "git", "test_build", "shell_other", "process"}:
            return
        for part in texts:
            body = codex_cost.clean(part)
            wrapped = part.startswith("{") and body != part
            apply("codex", "read" if tool == "read" else "inspect", body, wrapped=wrapped)

    def claude(tool, head, filename, text, images):
        if images or tool not in {"Bash", "Read"}:
            return
        if tool == "Read" or head in {"sed", "cat", "head", "tail"}:
            ext = Path(filename or "").suffix.lower()
            path = REF[:-4] + ext if ext in {".py", ".js", ".ts", ".tsx", ".swift"} else REF
            apply("claude", "read", text, path)
        else:
            apply("claude", "inspect", text)

    home = Path.home()
    a = codex_cost.audit(sorted(home.glob(".codex/sessions/*/*/*/*.jsonl")), codex)
    b = claude_cost.analyze(home / ".claude/projects", codex_cost.START, codex_cost.END, claude)
    return dict(groups=groups, codex=a["totals"]["tokens"],
                claude=sum(row["tokens"] for row in b["tools"].values()))


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2, sort_keys=True))
