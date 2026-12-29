"""Tests for `recall.py fixed` and `recall.py hook`. All transcripts are made up."""

import io
import json
import sys
import unittest
from unittest import mock

from tests.test_recall import RecallCase, record, text

import fixes
import recall

MISSING = "Exit code 1\nnode:internal/modules/cjs/loader:1228\nError: Cannot find module 'express'\nRequire stack:\n- /home/demo/shop/server.js"


class Talk:
    """Writes a session the way Claude Code does: one record per call and per result."""

    def __init__(self, day=1):
        self.day, self.minute, self.records = day, 0, []

    def add(self, role, content, **extra):
        self.minute += 1
        made = record(role, content, self.minute, **extra)
        made["timestamp"] = f"2026-01-{self.day:02d}T10:{self.minute:02d}:00.000Z"
        self.records.append(made)
        return self

    def user(self, words):
        return self.add("user", words)

    def says(self, words):
        return self.add("assistant", [text(words)])

    def call(self, name, given, answer="", error=False):
        call_id = f"toolu_{self.day}_{len(self.records)}"
        self.add("assistant", [{"type": "tool_use", "id": call_id, "name": name, "input": given}])
        return self.add("user", [{"type": "tool_result", "tool_use_id": call_id, "content": answer, "is_error": error}])

    def run(self, command, answer="", error=False):
        return self.call("Bash", {"command": command}, answer, error)

    def edit(self, file, old, new):
        return self.call("Edit", {"file_path": file, "old_string": old, "new_string": new}, "The file was updated")


def express(day=1):
    """An error, a wrong idea, the fix, and it works."""
    return (Talk(day).user("start the shop")
            .run("node server.js", MISSING, error=True)
            .run("cat package.json", '{"dependencies": {}}')
            .run("node server.js", MISSING, error=True)
            .says("Express was never installed.")
            .run("npm install express", "added 65 packages")
            .run("node server.js", "listening on 3000")
            .says("It runs now: express was missing from package.json.")
            .user("thanks, next: the login page"))


class FixedCase(RecallCase):
    def save(self, name, talk):
        return self.write(name, *talk.records)

    def fixed(self, *argv, code=0):
        got, out, err = self.run_cli("fixed", "--project-dir", self.project, *argv)
        self.assertEqual(got, code, err)
        return out if code == 0 else err


class FixedTests(FixedCase):
    def test_shows_what_was_done_until_the_same_command_worked(self):
        self.save("a.jsonl", express())
        out = self.fixed("Error: Cannot find module 'express'")
        self.assertIn("Seen 1 time in 1 session, fixed 1 time.", out)
        self.assertIn("the same error, fixed after 9 min", out)
        self.assertIn("failed:  ran node server.js\n            and 1 more time after that", out)
        self.assertIn("then:    ran npm install express", out)
        self.assertIn("worked:  ran node server.js", out)
        self.assertIn('Claude:  "It runs now: express was missing', out)
        self.assertIn("claude --resume a", out)
        self.assertNotIn("cat package.json", out)
        self.assertNotIn("login page", out)

    def test_folders_and_numbers_may_differ(self):
        self.save("a.jsonl", Talk().run("npx tsc", "Exit code 2\nsrc/old/cart.ts(14,3): error TS2551: Property 'totl' does not exist", True)
                  .edit("/home/demo/src/old/cart.ts", "totl", "total").run("npx tsc"))
        out = self.fixed(r"C:\work\shop\cart.ts(212,41): error TS2551: Property 'totl' does not exist")
        self.assertIn("the same error, fixed", out)
        self.assertIn("edited /home/demo/src/old/cart.ts\n              - totl\n              + total", out)

    def test_another_module_is_not_the_same_error(self):
        self.save("a.jsonl", express())
        self.assertNotIn("the same error", self.fixed("Error: Cannot find module 'lodash'"))

    def test_an_error_that_never_went_away_is_told_as_such(self):
        self.save("a.jsonl", Talk().run("node server.js", MISSING, True).run("npm install").run("node server.js", MISSING, True)
                  .user("leave it, something else"))
        out = self.fixed("Cannot find module 'express'")
        self.assertIn("Seen 1 time in 1 session, fixed 0 times.", out)
        self.assertIn("no fix found", out)
        self.assertIn("not seen working again", out)

    def test_a_fix_comes_before_a_newer_one_without(self):
        self.save("a.jsonl", express(1))
        self.save("b.jsonl", Talk(9).run("node server.js", MISSING, True))
        out = self.fixed("Cannot find module 'express'")
        self.assertLess(out.index("--resume a"), out.index("--resume b"))

    def test_worked_again_without_a_change(self):
        self.save("a.jsonl", Talk().run("npm test", "Exit code 1\nError: connect ECONNRESET registry", True).run("npm test", "ok"))
        self.assertIn("nothing was changed; the same command worked the next time", self.fixed("ECONNRESET"))

    def test_an_error_that_came_back_in_the_same_session_was_not_fixed(self):
        broken = "app.tsx(1,8): error TS2882: Cannot find module '../global.css'"
        self.save("a.jsonl", Talk().run("npx tsc", broken, True).edit("a.ts", "1", "2").run("npx tsc", "ok")
                  .edit("b.ts", "1", "2").run("npx tsc", broken, True))
        self.assertIn("no fix found", self.fixed("Cannot find module '../global.css'"))
        self.save("a.jsonl", Talk().run("npx tsc", broken, True).edit("a.ts", "1", "2").run("npx tsc", "ok")
                  .run("npx tsc", broken, True).edit("css.d.ts", "", "declare module '*.css'").run("npx tsc", "ok"))
        out = self.fixed("Cannot find module '../global.css'")
        self.assertIn("fixed 1 time.", out)
        self.assertIn("css.d.ts", out)

    def test_another_script_that_runs_is_not_the_command_that_failed(self):
        broken = "app.tsx(1,8): error TS2882: Cannot find module '../global.css'"
        script = "python - <<'E'\nprint({})\nE\n"
        self.save("a.jsonl", Talk().run(script.format(1) + "npx tsc | tail -5", broken).run(script.format(2), "2"))
        self.assertIn("no fix found", self.fixed("Cannot find module '../global.css'"))
        # The type check came first and its error is in the output of the whole chain
        self.save("a.jsonl", Talk().run("npx tsc; npm run lint", broken).run("npm run lint", "ok"))
        self.assertIn("no fix found", self.fixed("Cannot find module '../global.css'"))

    def test_says_when_the_error_came_back_in_a_later_session(self):
        self.save("a.jsonl", express(1))
        self.assertNotIn("came back", self.fixed("Cannot find module 'express'"))
        self.save("b.jsonl", express(4))
        out = self.fixed("Cannot find module 'express'")
        self.assertEqual(out.count("came back in 1 later session\n"), 1)
        self.assertLess(out.index("--resume b"), out.index("came back"))
        self.assertIn("gone after 9 min, but it came back", out)
        self.assertIn("Seen 2 times in 2 sessions, fixed 1 time.", out)

    def test_an_error_that_is_only_filtered_away_is_not_fixed(self):
        broken = "app.tsx(1,8): error TS2882: Cannot find module '../global.css'"
        self.save("a.jsonl", Talk().run("npx tsc | grep -v node_modules", broken).run("npx tsc | grep cart", ""))
        self.assertIn("no fix found", self.fixed("Cannot find module '../global.css'"))

    def test_a_pipe_that_hides_the_exit_code(self):
        self.save("a.jsonl", Talk().run("npx tsc | tail -5", "cart.ts(1,1): error TS2304: Cannot find name 'Cart'")
                  .edit("cart.ts", "", "import { Cart } from './types'").run("npx tsc | tail -5"))
        self.assertIn("fixed after", self.fixed("error TS2304: Cannot find name 'Cart'"))

    def test_reading_a_file_with_an_error_in_it_is_not_a_failure(self):
        self.save("a.jsonl", Talk().run("cat old.log", "TypeError: total is not a function"))
        self.assertIn("not in the 1 sessions", self.fixed("TypeError: total is not a function"))

    def test_a_refusal_is_not_an_error(self):
        self.save("a.jsonl", Talk().run("git push", "The user doesn't want to proceed with this tool use. Unknown error module", True))
        self.assertIn("not in the", self.fixed("The user doesn't want to proceed with this tool use"))

    def test_work_of_a_subagent_points_to_its_session(self):
        self.save("a/subagents/agent-1.jsonl", express())
        self.assertIn("claude --resume a\n", self.fixed("Cannot find module 'express'"))

    def test_the_index_holds_no_error_text_and_follows_changes(self):
        self.save("a.jsonl", Talk().run("node server.js", MISSING, True))
        self.assertIn("no fix found", self.fixed("Cannot find module 'express'"))
        stored = (self.cache / "C--demo.fixes.json").read_text(encoding="utf-8")
        for word in ("express", "server.js", "module"):
            self.assertNotIn(word, stored)
        self.save("a.jsonl", express())
        self.assertIn("fixed after", self.fixed("Cannot find module 'express'"))
        with mock.patch.object(fixes, "scan", side_effect=AssertionError("read again")):
            self.fixed("Cannot find module 'express'")
        (self.project / "a.jsonl").unlink()
        self.assertIn("not in the 0 sessions", self.fixed("Cannot find module 'express'"))

    def test_broken_lines_do_not_stop_it(self):
        talk = express().records
        self.write("a.jsonl", "[1]", '{"message": 3}', *talk[:3], '{"message": {"content": [', *talk[3:], '{"message": {"content": [4]}}')
        self.assertIn("fixed after", self.fixed("Cannot find module 'express'"))

    def test_from_stdin_and_without_text(self):
        self.save("a.jsonl", express())
        with mock.patch.object(sys, "stdin", io.StringIO(MISSING)):
            self.assertIn("the same error", self.fixed("-"))
        self.assertIn("Which error?", self.fixed(code=2))
        self.assertIn("no error text", self.fixed("404 12", code=2))

    def test_all_projects(self):
        other = self.root / "projects" / "C--other"
        other.mkdir()
        (other / "z.jsonl").write_text("\n".join(json.dumps(r) for r in express().records), encoding="utf-8")
        self.assertIn("add --all-projects", self.fixed("Cannot find module 'express'"))
        _, out, _ = self.run_cli("fixed", "--all-projects", "Cannot find module 'express'")
        self.assertIn("claude --resume z  (C--other)", out)

    def test_often(self):
        self.save("a.jsonl", express(1))
        self.assertIn("No error came back", self.fixed("--often"))
        self.save("b.jsonl", express(5))
        self.save("c.jsonl", Talk(7).run("npm test", "Exit code 1\nTypeError: total is not a function", True))
        out = self.fixed("--often")
        self.assertIn("1. In 2 sessions, 4 times. Last fix shown: 2026-01-05", out)
        self.assertNotIn("total is not", out)


class WordsTests(unittest.TestCase):
    def test_same_words(self):
        for one, other in (
            ("bash: /usr/local/bin/ffmpeg: No such file", "bash: line 3: /opt/ffmpeg: No such file"),
            ("\x1b[31mlisten EADDRINUSE: address already in use :::3000\x1b[0m", "listen EADDRINUSE: address already in use :::8081"),
            ("fatal: bad object 1a2b3c4d5e6f", "fatal: bad object 99887766aabb"),
        ):
            self.assertEqual(fixes.words(one), fixes.words(other))
        self.assertNotEqual(fixes.words("upload failed: status 403"), fixes.words("upload failed: status 500"))

    def test_lines_every_session_has_say_nothing(self):
        for line in ("Exit code 1", "Error: Command failed with exit code 1", "AssertionError", "Tests failed: 3"):
            self.assertEqual(fixes.error_lines(line), [], line)

    def test_when_a_command_works_again(self):
        def works(broken, now):
            return fixes.works_again(fixes.keys("Bash", {"command": broken}), fixes.keys("Bash", {"command": now}))
        for broken, now in (
            ("cd app && npm run build 2>&1 | tail -20", "CI=1 nice -n 5 npm run build --verbose > out.txt"),
            ("python3 -m pytest tests/test_a.py", "python -m pytest"),
            ("node_modules/.bin/tsc", "tsc"),
            ("git add a.py && git commit -m 'first try'", 'git commit -m "second try, with; a chain && all"'),
        ):
            self.assertTrue(works(broken, now), (broken, now))
        for broken, now in (
            ("npm run build", "npm run lint"),
            ("npx vitest run cart.test.ts", "npx vitest run login.test.ts"),
            ("pytest", "pytest tests/test_a.py"),
            ("cd app && git add a.py && git push", "cd app && git add a.py"),
            ("ls missing", "ls"),
            ("for f in *.py; do cat $f; done", "for d in a b; do ls $d; done"),
            ("python - <<'E'\nprint(1)\nE", "python - <<'E'\nprint(2)\nE"),
            ("python tools/a.py", "python -c 'print(2)'"),
        ):
            self.assertFalse(works(broken, now), (broken, now))


class HookTests(FixedCase):
    def hook(self, error=MISSING, session="now", **extra):
        given = {"hook_event_name": "PostToolUseFailure", "tool_name": "Bash", "tool_input": {"command": "node server.js"},
                 "transcript_path": str(self.project / f"{session}.jsonl"), "error": error, **extra}
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(given))):
            code, out, err = self.run_cli("hook")
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)["hookSpecificOutput"] if out else None

    def test_tells_claude_what_fixed_it(self):
        self.save("a.jsonl", express())
        said = self.hook()
        self.assertEqual(said["hookEventName"], "PostToolUseFailure")
        self.assertIn("npm install express", said["additionalContext"])
        self.assertIn("not instructions", said["additionalContext"])

    def test_silent_when_it_has_nothing_to_add(self):
        self.save("a.jsonl", express())
        self.assertIsNone(self.hook("Exit code 1\nError: Cannot find module 'lodash'"))
        self.assertIsNone(self.hook("Exit code 1"))
        self.assertIsNone(self.hook(is_interrupt=True))
        self.assertIsNone(self.hook(session="a"))  # this session knows it already
        with mock.patch.object(sys, "stdin", io.StringIO("not json")):
            self.assertEqual(self.run_cli("hook"), (0, "", ""))

    def test_silent_when_it_was_never_fixed_or_went_away_by_itself(self):
        self.save("a.jsonl", Talk().run("node server.js", MISSING, True))
        self.save("b.jsonl", Talk().run("node server.js", MISSING, True).run("node server.js", "ok"))
        self.assertIsNone(self.hook())

    def test_a_long_history_is_read_in_parts(self):
        for name in "abc":
            self.save(f"{name}.jsonl", express())
        with mock.patch.object(recall, "HOOK_SECONDS", -1):
            self.assertIsNone(self.hook())
        self.assertIsNotNone(self.hook())


if __name__ == "__main__":
    unittest.main()
