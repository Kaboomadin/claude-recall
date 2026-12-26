"""Tests for scripts/recall.py. Run from the repo root: python -m unittest

Every transcript here is made up and written to a temp folder. Nothing reads
the real ones under ~/.claude.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import recall  # noqa: E402


def record(role, content, minute=0, **extra):
    return {
        "type": role,
        "timestamp": f"2026-01-01T10:{minute:02d}:00.000Z",
        "uuid": f"u{minute}",
        "message": {"role": role, "content": content},
        **extra,
    }


def text(value):
    return {"type": "text", "text": value}


class RecallCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "projects" / "C--demo"
        self.project.mkdir(parents=True)
        self.cache = self.root / "cache"
        # Both point at the temp folder, so no test can reach ~/.claude.
        for name, value in (("PROJECTS_DIR", self.root / "projects"), ("CACHE_DIR", self.cache)):
            patcher = mock.patch.object(recall, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, *records):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = recall.main([str(a) for a in argv])
        return code, out.getvalue(), err.getvalue()

    def extract(self, path, *flags):
        code, out, _ = self.run_cli("extract", path, *flags)
        self.assertEqual(code, 0)
        return out


class IndexTests(RecallCase):
    def index(self):
        code, out, _ = self.run_cli("index", "--project-dir", self.project)
        self.assertEqual(code, 0)
        data = json.loads((self.cache / "C--demo.json").read_text(encoding="utf-8"))
        return out, {s["sessionId"]: s for s in data["sessions"]}, data

    def test_title_and_time_range(self):
        self.write("a.jsonl", record("user", "Why did we drop Postgres?", 1), record("assistant", [text("Cost.")], 5))
        _, sessions, _ = self.index()
        self.assertEqual(sessions["a"]["title"], "Why did we drop Postgres?")
        self.assertEqual(sessions["a"]["titleSource"], "first-user-text")
        self.assertEqual(sessions["a"]["firstTs"], "2026-01-01T10:01:00.000Z")
        self.assertEqual(sessions["a"]["lastTs"], "2026-01-01T10:05:00.000Z")

    def test_ai_title_beats_first_message(self):
        self.write("a.jsonl", record("user", "hello"), {"type": "ai-title", "aiTitle": "Dropping Postgres"})
        _, sessions, _ = self.index()
        self.assertEqual(sessions["a"]["title"], "Dropping Postgres")
        self.assertEqual(sessions["a"]["titleSource"], "ai-title")

    def test_title_skips_noise_and_meta(self):
        self.write(
            "a.jsonl",
            record("user", "<command-name>/clear</command-name>", 1),
            record("user", "injected by the host", 2, isMeta=True),
            record("user", "the first real question", 3),
        )
        _, sessions, _ = self.index()
        self.assertEqual(sessions["a"]["title"], "the first real question")

    def test_session_without_text_is_untitled(self):
        self.write("a.jsonl", {"type": "summary"})
        _, sessions, _ = self.index()
        self.assertEqual(sessions["a"]["title"], "(untitled session)")

    def test_broken_lines_are_skipped(self):
        self.write("a.jsonl", record("user", "still found", 1), "[1, 2]", '{"type": "user", "mess')
        _, sessions, _ = self.index()
        self.assertEqual(sessions["a"]["title"], "still found")

    def test_sessions_are_ordered_by_start(self):
        self.write("a.jsonl", record("user", "later", 9))
        self.write("b.jsonl", record("user", "earlier", 1))
        _, _, data = self.index()
        self.assertEqual([s["sessionId"] for s in data["sessions"]], ["b", "a"])

    def test_second_run_reuses_rescans_and_forgets(self):
        self.write("same.jsonl", record("user", "unchanged"))
        self.write("gone.jsonl", record("user", "deleted later"))
        changed = self.write("changed.jsonl", record("user", "old title"))
        out, _, _ = self.index()
        self.assertIn("(3 scanned, 0 reused from cache)", out)

        (self.project / "gone.jsonl").unlink()
        self.write("changed.jsonl", record("user", "a new and longer title"))
        os.utime(changed, (1, 1))
        out, sessions, _ = self.index()
        self.assertIn("(1 scanned, 1 reused from cache)", out)
        self.assertEqual(set(sessions), {"same", "changed"})
        self.assertEqual(sessions["changed"]["title"], "a new and longer title")

    def test_damaged_cache_is_rebuilt(self):
        self.write("a.jsonl", record("user", "question"))
        self.cache.mkdir()
        (self.cache / "C--demo.json").write_text("{not json", encoding="utf-8")
        _, sessions, _ = self.index()
        self.assertEqual(set(sessions), {"a"})

    def test_empty_project_explains_itself(self):
        out, sessions, _ = self.index()
        self.assertEqual(sessions, {})
        self.assertIn("No sessions found", out)

    def test_missing_project_fails(self):
        code, _, err = self.run_cli("index", "--project-dir", self.root / "nope")
        self.assertEqual(code, 1)
        self.assertIn("Project dir not found", err)

    def test_slug_takes_the_casing_on_disk(self):
        self.assertEqual(recall.derive_slug("c:\\demo"), "C--demo")
        self.assertEqual(recall.derive_slug("/home/me/new.app"), "-home-me-new-app")


class ExtractTests(RecallCase):
    def test_keeps_conversation_and_drops_the_rest(self):
        path = self.write(
            "a.jsonl",
            record("user", "plain question", 1),
            record("assistant", [{"type": "thinking", "thinking": "private thought"}, text("the answer")], 2),
            record("user", [{"type": "image", "source": {"data": "IMAGEDATA"}}], 3),
            record("user", "<task-notification>done</task-notification>", 4),
            record("user", "agentId: abc (use SendMessage to continue)", 5),
            record("user", "meta text", 6, isMeta=True),
            record("assistant", "inline subagent", 7, isSidechain=True),
            {"type": "system", "message": {"content": "system text"}},
        )
        self.assertEqual(
            self.extract(path),
            "[user 2026-01-01T10:01:00.000Z u1]\nplain question\n\n"
            "[assistant 2026-01-01T10:02:00.000Z u2]\nthe answer\n",
        )

    def test_out_writes_utf8_file(self):
        path = self.write("a.jsonl", record("user", "caf\u00e9 \u2192 \u2713"))
        target = self.root / "new" / "folder" / "out.txt"
        out = self.extract(path, "--out", target)
        self.assertIn("Extracted 1 turns (0 from sidechains)", out)
        self.assertIn("caf\u00e9 \u2192 \u2713", target.read_text(encoding="utf-8"))

    def test_missing_file_fails(self):
        code, _, err = self.run_cli("extract", self.project / "nope.jsonl")
        self.assertEqual(code, 1)
        self.assertIn("Session file not found", err)

    def test_grep_keeps_one_turn_either_side(self):
        words = ["zero", "one", "two NEEDLE", "three", "four", "five"]
        path = self.write("a.jsonl", *(record("user", w, i) for i, w in enumerate(words)))
        kept = [line for line in self.extract(path, "--grep", "needle").splitlines() if line and line[0] != "["]
        self.assertEqual(kept, ["one", "two NEEDLE", "three"])

    def test_grep_does_not_repeat_shared_context(self):
        path = self.write("a.jsonl", *(record("user", w, i) for i, w in enumerate(["hit a", "between", "hit b"])))
        self.assertEqual(self.extract(path, "--grep", "hit").count("between"), 1)


class ToolTests(RecallCase):
    def setUp(self):
        super().setUp()
        self.path = self.write(
            "a.jsonl",
            record("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": "npm  run\nbuild"}}], 1),
            record("user", [{"type": "tool_result", "content": [text("built in 3s")]}], 2),
            record("assistant", [{"type": "tool_use", "name": "Custom", "input": {"depth": 2}}], 3),
        )

    def test_tools_are_left_out_by_default(self):
        self.assertEqual(self.extract(self.path), "")

    def test_include_tools_gives_one_line_each(self):
        out = self.extract(self.path, "--include-tools")
        self.assertIn("[tool: Bash] npm run build\n", out)
        self.assertIn("[tool result] built in 3s\n", out)
        self.assertIn('[tool: Custom] {"depth": 2}\n', out)

    def test_long_result_is_clipped_and_blobs_removed(self):
        path = self.write(
            "b.jsonl",
            record("user", [{"type": "tool_result", "content": "A" * 5000 + " " + "word " * 500}]),
        )
        line = self.extract(path, "--include-tools").splitlines()[1]
        self.assertTrue(line.startswith("[tool result] <blob> word"))
        self.assertTrue(line.endswith("..."))
        self.assertLessEqual(len(line), len("[tool result] ") + recall.MAX_TOOL_CHARS + 3)

    def test_clip_is_centred_on_the_grep_term(self):
        body = "word " * 1000 + "NEEDLE " + "word " * 1000
        path = self.write("b.jsonl", record("user", [{"type": "tool_result", "content": body}]))
        out = self.extract(path, "--include-tools", "--grep", "needle")
        self.assertIn("NEEDLE", out)
        self.assertLess(len(out), 600)


class SidechainTests(RecallCase):
    def setUp(self):
        super().setUp()
        self.path = self.write("a.jsonl", record("user", "main first", 1), record("user", "main last", 3))
        self.write("a/subagents/agent-7.jsonl", record("assistant", "from the subagent", 2, isSidechain=True))

    def test_left_out_by_default(self):
        self.assertNotIn("from the subagent", self.extract(self.path))

    def test_merged_by_time_and_labelled(self):
        out = self.extract(self.path, "--include-sidechains")
        self.assertIn("[assistant 2026-01-01T10:02:00.000Z u2 agent-7]\nfrom the subagent", out)
        self.assertLess(out.index("main first"), out.index("from the subagent"))
        self.assertLess(out.index("from the subagent"), out.index("main last"))


if __name__ == "__main__":
    unittest.main()
