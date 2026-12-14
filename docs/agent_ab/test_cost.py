import json
import tempfile
import unittest
from pathlib import Path

from docs.agent_ab import claude_cost as claude, codex_cost as codex


class CostTest(unittest.TestCase):
    def test_replay(self):
        body = "".join(f"distinct line {i}\n" for i in range(80))
        replay = codex.Replay()
        self.assertEqual(replay.score(body), (0, 0))
        saved = codex.size(body) - 32
        self.assertEqual(replay.score("prefix\n" + body), (0, saved))
        self.assertEqual(replay.score(body), (saved, saved))
        self.assertEqual(codex.clean(json.dumps(dict(chunk_id="a", output=body))), body)

    def test_codex(self):
        usage = dict(turn_id="t", response_id="r", usage={"input_tokens": 20})
        rows = [("session_meta", dict(id="s")), ("token_usage_record", usage),
                ("token_usage_record", usage),
                ("response_item", dict(type="function_call_output", call_id="1",
                                       output=[dict(text=" x"*2500), dict(image_url="img")]))]
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "session.jsonl"
            path.write_text("".join(json.dumps(dict(type=k, payload=p,
                timestamp=codex.START.isoformat()))+"\n" for k, p in rows))
            import os
            os.utime(path, (codex.END.timestamp(), codex.END.timestamp()))
            report = codex.audit([path])
        self.assertEqual(report["usage"]["input_tokens"], 20)
        self.assertEqual(report["totals"]["cap2k"], 500)
        self.assertEqual(report["totals"]["images"], 1)

    def test_claude(self):
        msg = dict(id="a", usage=dict(input_tokens=20), content=[
            dict(type="tool_use", id="1", name="Bash", input=dict(command="cd dir && cat file"))])
        result = dict(content=[dict(type="tool_result", tool_use_id="1", content=" x"*2500)])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "project/session.jsonl"
            path.parent.mkdir()
            path.write_text("".join(json.dumps(dict(type=k, message=p, timestamp=t.isoformat()))+"\n"
                for k, p, t in [("assistant", msg, codex.START), ("assistant", msg, codex.START),
                                ("user", result, codex.START), ("user", result, codex.END)]))
            report = claude.analyze(Path(d), codex.START, codex.END)
        self.assertEqual(report["usage"]["input_tokens"], 20)
        self.assertEqual(report["bash_by_leading_command"]["cat"]["over_2k_excess"], 500)
