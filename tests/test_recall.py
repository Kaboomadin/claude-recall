"""Tests for scripts/recall.py. Run from the repo root: python -m unittest

Every transcript here is made up and written to a temp folder. Nothing reads
the real ones under ~/.claude.
"""

import contextlib
import io
import json
import os
import subprocess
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

    def test_name_given_by_the_user_beats_the_ai_title(self):
        self.write(
            "a.jsonl",
            record("user", "hi", 1),
            {"type": "custom-title", "customTitle": "Old name"},
            {"type": "ai-title", "aiTitle": "Greeting"},
            {"type": "custom-title", "customTitle": "Proxy work"},
        )
        _, sessions, _ = self.index()
        self.assertEqual(sessions["a"]["title"], "Proxy work")
        self.assertEqual(sessions["a"]["titleSource"], "custom-title")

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

    def test_cache_from_an_older_version_is_rebuilt(self):
        self.write("a.jsonl", record("user", "question"))
        _, _, data = self.index()
        data["schemaVersion"] = 1
        data["sessions"][0]["title"] = "title from the old rules"
        (self.cache / "C--demo.json").write_text(json.dumps(data), encoding="utf-8")
        _, sessions, _ = self.index()
        self.assertEqual(sessions["a"]["title"], "question")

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


class FirstUseTests(RecallCase):
    """What somebody runs into between the README and the first answer."""

    def start_in(self, folder):
        folder.mkdir(parents=True, exist_ok=True)
        before = os.getcwd()
        os.chdir(folder)
        self.addCleanup(os.chdir, before)
        return Path.cwd()

    def folder_for(self, cwd):
        made = recall.PROJECTS_DIR / recall.derive_slug(str(cwd))
        made.mkdir(parents=True)
        return made

    def test_wrong_folder_lists_the_ones_with_sessions(self):
        self.start_in(self.root / "elsewhere")
        for command in (["index"], ["search", "x"]):
            code, _, err = self.run_cli(*command)
            self.assertEqual(code, 1)
            self.assertIn(f'--project-dir "{self.project}"', err)

    def test_subfolder_names_the_project_above_it_first(self):
        shop = self.start_in(self.root / "shop")
        above = self.folder_for(shop)
        for i in range(6):
            (recall.PROJECTS_DIR / f"newer-{i}").mkdir()
        self.start_in(shop / "src" / "deep")
        _, _, err = self.run_cli("index")
        self.assertEqual(err.split("--project-dir ")[1].strip(), f'"{above}"')
        self.assertIn("(3 more in", err)

    def test_no_sessions_at_all_says_so(self):
        with mock.patch.object(recall, "PROJECTS_DIR", self.root / "none"):
            code, _, err = self.run_cli("index")
        self.assertEqual(code, 1)
        self.assertIn("no recorded sessions", err)
        self.assertIn("CLAUDE_CONFIG_DIR", err)

    def test_folder_name_is_enough(self):
        self.write("a.jsonl", record("user", "hello"))
        code, out, _ = self.run_cli("index", "--project-dir", "C--demo")
        self.assertEqual(code, 0)
        self.assertIn("Indexed 1 sessions", out)

    def test_config_dir_is_followed(self):
        config = self.root / "work config"
        project = config / "projects" / "mine"
        project.mkdir(parents=True)
        (project / "a.jsonl").write_text(json.dumps(record("user", "moved")), encoding="utf-8")
        env = dict(os.environ, CLAUDE_CONFIG_DIR=str(config), CLAUDE_CODE_PROJECT_DIR_NAME="mine")
        done = subprocess.run([sys.executable, recall.__file__, "index"], env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Indexed 1 sessions", done.stdout)
        self.assertTrue((config / "recall-cache" / "mine.json").is_file())

    def test_long_folder_name_is_found_by_its_start(self):
        long = "/home/me/" + "a" * 300
        cut = recall.PROJECTS_DIR / (recall.derive_slug(long)[:200] + "-1x2y3z")
        try:
            cut.mkdir()
        except OSError:
            self.skipTest("this system does not allow a path this long")
        self.assertEqual(recall.derive_slug(long), cut.name)
        cut.with_name(cut.name[:-1] + "q").mkdir()
        self.assertNotEqual(recall.derive_slug(long), cut.name)

    def test_extract_takes_the_id_that_search_prints(self):
        self.write("a-1.jsonl", record("user", "the proxy"))
        self.assertIn("the proxy", self.extract("a-1"))
        self.assertIn("the proxy", self.extract("C--demo/a-1"))

    def test_grep_without_a_match_says_so(self):
        path = self.write("a.jsonl", record("user", "hello"))
        code, out, err = self.run_cli("extract", path, "--grep", "nope")
        self.assertEqual((code, out), (0, ""))
        self.assertIn("No turn in this session mentions: nope", err)
        self.assertIn("--include-tools", err)

    def test_search_words_without_quotes(self):
        self.write("a.jsonl", record("user", "the proxy workaround"))
        code, out, _ = self.run_cli("search", "proxy", "workaround", "--project-dir", self.project)
        self.assertEqual(code, 0)
        self.assertIn("a  1 turn", out)

    def test_searches_that_cannot_match_are_refused(self):
        self.write("a.jsonl", record("user", "hello"))
        for words in ([""], ["x", "--since", "2026-09-01", "--until", "2026-08-01"]):
            code, out, err = self.run_cli("search", *words, "--project-dir", self.project)
            self.assertEqual((code, out), (2, ""))
            self.assertTrue(err)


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


class ReminderTests(RecallCase):
    NOTE = "<system-reminder>\nhost note\n</system-reminder>"

    def kept(self, content, *flags):
        """What extract keeps of a one-message session, without its header line."""
        out = self.extract(self.write("a.jsonl", record("user", content)), *flags)
        return out.partition("\n")[2].strip()

    def test_question_after_a_reminder_is_kept(self):
        for content in (
            f"{self.NOTE}\nreal question",
            f"{self.NOTE}\n{self.NOTE}\n\nreal question",
            [text(self.NOTE), text("real question")],
        ):
            with self.subTest(content=content):
                self.assertEqual(self.kept(content), "real question")

    def test_question_becomes_the_title(self):
        path = self.write("a.jsonl", record("user", f"{self.NOTE}\nreal question"))
        self.assertEqual(recall.scan_session_file(path)[0], "real question")

    def test_pure_noise_is_still_dropped(self):
        for content in (
            self.NOTE,
            self.NOTE + self.NOTE,
            "<system-reminder>never closed",
            f"{self.NOTE}<command-name>/clear</command-name>",
            "<command-name>/x</command-name>\n<command-args></command-args>",
            "<command-message>x</command-message>\n<command-name>/x</command-name>",
        ):
            with self.subTest(content=content):
                self.assertEqual(self.kept(content), "")

    def test_a_reminder_quoted_later_is_left_alone(self):
        self.assertEqual(self.kept(f"what is this? {self.NOTE}"), f"what is this? {self.NOTE}")

    def test_tool_result_after_a_reminder_is_kept(self):
        content = [text(self.NOTE), {"type": "tool_result", "content": "exit 0"}]
        self.assertEqual(self.kept(content, "--include-tools"), "[tool result] exit 0")


class CommandTests(RecallCase):
    NAME = "<command-name>/goal</command-name>"
    MESSAGE = "<command-message>goal</command-message>"
    ARGS = "<command-args>fix the login page\nand test it</command-args>"

    def test_words_after_a_command_are_kept(self):
        for content in (
            f"{self.NAME}\n            {self.MESSAGE}\n            {self.ARGS}",
            f"{self.MESSAGE}\n{self.NAME}\n{self.ARGS}",
            f"{ReminderTests.NOTE}\n{self.NAME}{self.ARGS}",
        ):
            with self.subTest(content=content):
                path = self.write("a.jsonl", record("user", content))
                self.assertIn("]\n/goal fix the login page\nand test it\n", self.extract(path))
                self.assertEqual(recall.scan_session_file(path)[0], "/goal fix the login page\nand test it")

    def test_search_finds_them(self):
        self.write("a.jsonl", record("user", f"{self.NAME}{self.ARGS}"))
        _, out, _ = self.run_cli("search", "login page", "--project-dir", self.project)
        self.assertIn("/goal fix the login page and test it", out)

    def test_a_message_about_the_tags_is_left_alone(self):
        path = self.write("a.jsonl", record("user", f"what does {self.NAME} mean?"))
        self.assertIn(f"what does {self.NAME} mean?", self.extract(path))


class SummaryTests(RecallCase):
    """After compaction Claude Code writes its summary as a user record."""

    SUMMARY = record("user", "This session is being continued. The user wants the PROXY fixed.", 5, isCompactSummary=True)

    def test_is_not_shown_as_the_users_words(self):
        path = self.write("a.jsonl", record("user", "fix it", 1), self.SUMMARY)
        out = self.extract(path)
        self.assertIn("[user 2026-01-01T10:01", out)
        self.assertIn("[summary 2026-01-01T10:05", out)
        self.assertNotIn("[user 2026-01-01T10:05", out)

    def test_is_never_the_title(self):
        self.write("a.jsonl", self.SUMMARY, record("user", "now the login page", 6))
        self.assertEqual(recall.scan_session_file(self.project / "a.jsonl")[0], "now the login page")

    def test_search_shows_the_words_themselves_when_it_can(self):
        self.write("a.jsonl", record("user", "the proxy fails", 1), self.SUMMARY)
        self.write("b.jsonl", self.SUMMARY)
        _, out, _ = self.run_cli("search", "proxy", "--project-dir", self.project)
        self.assertIn("a  2 turns\n    the proxy fails", out)
        self.assertIn("b  1 turn\n    [summary] This session", out)


class SearchTests(RecallCase):
    def search(self, *argv):
        code, out, _ = self.run_cli("search", *argv, "--project-dir", self.project)
        self.assertEqual(code, 0)
        return out

    def test_lists_matching_sessions_newest_first(self):
        self.write("old.jsonl", record("user", "the PROXY workaround", 1), record("user", "proxy again", 2))
        self.write("new.jsonl", record("user", "about the proxy", 5))
        self.write("other.jsonl", record("user", "something else", 6))
        out = self.search("proxy")
        self.assertLess(out.index("new  1 turn\n"), out.index("old  2 turns\n"))
        self.assertIn("    proxy again", out)
        self.assertNotIn("other", out)

    def test_all_the_words_count_when_nobody_wrote_the_phrase(self):
        self.write("a.jsonl", record("user", "the login page has no limit yet, add a rate", 1))
        self.write("b.jsonl", record("user", "a rate", 2), record("user", "a limit", 3))
        out = self.search("rate limit")
        self.assertIn("No session has exactly: rate limit.", out)
        self.assertIn("a  1 turn\n    the login page", out)
        self.assertNotIn("b  ", out)
        self.write("c.jsonl", record("user", "the rate limit", 4))
        out = self.search("rate limit")
        self.assertIn("c  1 turn\n", out)
        self.assertNotIn("a  1 turn", out)
        self.assertNotIn("exactly", out)

    def test_tools_only_on_request(self):
        self.write("a.jsonl", record("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": "npm run build"}}]))
        self.assertIn("No session mentions", self.search("npm run"))
        self.assertIn("[tool: Bash] npm run build", self.search("npm run", "--include-tools"))

    def test_text_written_into_a_file_is_found(self):
        edit = {"file_path": "C:\\app\\login.py", "old_string": "x", "new_string": "a = 1\n" * 200 + "retry_limit = 5"}
        self.write("a.jsonl", record("assistant", [{"type": "tool_use", "name": "Edit", "input": edit}]))
        out = self.search("retry_limit", "--include-tools")
        self.assertIn("a  1 turn\n", out)
        self.assertIn("retry_limit = 5", out)
        self.assertIn("[tool: Edit] C:\\app\\login.py\n", self.extract(self.project / "a.jsonl", "--include-tools"))

    def test_subagents_only_on_request(self):
        self.write("a.jsonl", record("user", "main", 1))
        self.write("a/subagents/agent-7.jsonl", record("assistant", "the proxy is fine", 2, isSidechain=True))
        self.assertIn("No session mentions", self.search("proxy"))
        self.assertIn("a  1 turn\n    the proxy is fine", self.search("proxy", "--include-sidechains"))

    def test_all_projects_names_the_project(self):
        self.write("a.jsonl", record("user", "the proxy here", 1))
        self.write("../C--other/b.jsonl", record("user", "the Proxy there", 2))
        self.assertNotIn("there", self.search("proxy"))
        code, out, _ = self.run_cli("search", "proxy", "--all-projects")
        self.assertEqual(code, 0)
        self.assertLess(out.index("C--other/b  1 turn\n    the Proxy there"), out.index("C--demo/a  1 turn\n"))

    def test_since_and_until_include_both_days(self):
        def on(day, body):
            return dict(record("user", body), timestamp=f"2026-08-{day}T23:59:00.000Z")
        self.write("a.jsonl", on("01", "proxy one"), on("02", "proxy two"), on("03", "proxy three"))
        self.assertIn("a  3 turns\n    proxy three", self.search("proxy"))
        self.assertIn("a  2 turns\n    proxy three", self.search("proxy", "--since", "2026-08-02"))
        self.assertIn("a  2 turns\n    proxy two", self.search("proxy", "--until", "2026-08-02"))
        self.assertIn("a  1 turn\n    proxy two", self.search("proxy", "--since", "2026-08-02", "--until", "2026-08-02"))
        self.assertIn("No session mentions", self.search("proxy", "--since", "2026-08-04"))

    def test_a_wrong_date_is_refused(self):
        with self.assertRaises(SystemExit):
            self.run_cli("search", "x", "--since", "August", "--project-dir", self.project)

    def test_missing_project_fails(self):
        code, _, err = self.run_cli("search", "x", "--project-dir", self.root / "nope")
        self.assertEqual(code, 1)
        self.assertIn("Project dir not found", err)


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
