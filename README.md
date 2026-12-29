# recall

A Claude Code skill that finds something you discussed in a **past session** and answers with a
verbatim quote, its timestamp, and a `claude --resume` pointer back to that session.

Claude Code already writes every session to disk as JSONL. Nothing reads them back. So the moment a
decision, a number, or a reason lives only in a conversation from three weeks ago, it is gone in
practice, even though the bytes are right there on your disk.

This makes them searchable, on demand, with no infrastructure. And when an error comes back, it can
show [what fixed it the last time](#what-fixed-it-last-time).

## What it is not

It is not a memory system and does not try to be one. It never writes to your memory or notes files,
never runs in the background, and never sends anything anywhere. It reads transcripts you already
have when you ask it a question, and stays inert otherwise.

## Requirements

- **Claude Code**, with at least one recorded session under `~/.claude/projects/`
- **Python 3.8+** on PATH. The script is stdlib only, so there is nothing to `pip install`
- **ripgrep** (`rg`) is optional, used only by the corpus-wide fallback when the normal flow misses

No database, no embeddings, no API key, no network access, no daemon, no scheduled task.

## Install

Either drop the folder in yourself:

```
# personal (all projects)
git clone https://github.com/Kaboomadin/claude-recall "$HOME/.claude/skills/recall"

# or per project
git clone https://github.com/Kaboomadin/claude-recall .claude/skills/recall
```

Or via the skills CLI:

```
npx skills add Kaboomadin/claude-recall --skill recall --agent claude-code
```

The commands on this page work as they are in PowerShell, Git Bash, and any shell on macOS and Linux.
They write `$HOME` because PowerShell hands `~` to other programs unchanged. In `cmd`, use `%USERPROFILE%`.

## First run

Go to a folder where you have used Claude Code, and build the index once. It is incremental afterwards,
keyed on mtime and size. On macOS and Linux the command is usually `python3`:

```
python "$HOME/.claude/skills/recall/scripts/recall.py" index
```

**Read what it prints.** It reports the project directory, the slug, and the number of sessions
indexed. Claude Code keeps sessions per folder it was started in, so in any other folder this says
**Project dir not found** and lists the folders that do have sessions. Go to the right one, or pass it:

```
python "$HOME/.claude/skills/recall/scripts/recall.py" index --project-dir "<the right one>"
```

The cache lands at `~/.claude/recall-cache/<slug>.json`. It is regenerated, never hand-edited.
If you moved Claude Code's folder with `CLAUDE_CONFIG_DIR`, the script reads and writes there instead.

## Use

Just ask Claude, in the project whose history you want searched:

```
didn't we discuss why we dropped the Postgres approach?
what did I say about the pricing on that kit?
which session was the proxy workaround in?
how did we fix this EADDRINUSE error the last time?
```

Claude picks at most three candidate sessions from the index, extracts only those, and answers with a
quote or tells you plainly that it did not find it. There is no third option; it will not
manufacture a vague recollection.

## How it works

Three tiers, each only paying for what the question needs.

1. **Index.** Walk the project's `.jsonl` files, pull title, session id, and first/last timestamp
   into one flat JSON cache. Incremental, sub-2s on a 581MB corpus.
2. **Choose.** Claude reads the ~15KB cache and picks 1 to 3 plausible sessions by title and date
   range. This is a judgement step on purpose. There is no vector search and none is wanted.
3. **Extract.** Pull *text only* out of the chosen transcripts. Tool payloads, inline base64 images
   are dropped by construction, because by default the extractor only reads `text` blocks. Messages
   that are only host control text are dropped too; a question typed after such a block is kept.
   Pass `--include-tools` when you need the opposite: commands run, files touched, URLs fetched.
   Those live in tool blocks, so the default is blind to them. Tool lines are clipped to 400
   characters and the window centres on your `--grep` term, so the output stays small.

Measured on a real 581MB / 72-session corpus:

| | |
|---|---|
| Largest session | 144.9MB to 194KB (0.132%), 446 turns, 0.4s |
| Zero base64 runs, zero tool payloads | in the output |
| `--grep` on that session | 446 turns down to 18 |
| Smallest session | 1 turn, no crash |
| 68.8MB session, default | 80KB (0.111%), 0.2s |
| Same, `--include-tools` | 273KB (0.378%), 0.2s, no base64 |

When you know a word but not the session, `search` lists every session of the project that mentions it,
newest first, with the last match. It needs no ripgrep:

```
python "$HOME/.claude/skills/recall/scripts/recall.py" search "proxy workaround"
```

Each hit starts with its time and session id. Read more of it, or open the session again:

```
python "$HOME/.claude/skills/recall/scripts/recall.py" extract <session id> --grep "proxy workaround"
claude --resume <session id>
```

Too many hits? `--since 2026-08-01` and `--until 2026-08-31` keep only messages from those days
(UTC, both days included). `--include-tools` and `--include-sidechains` widen the search to tool calls and
to the work of subagents. `--all-projects` looks in every project instead of only the current one.

Subagent transcripts are not inline in the session file; they are sibling files under
`<dir>/<sessionId>/subagents/agent-*.jsonl`. Without `--include-sidechains` that directory is never
opened.

## What fixed it last time

Nobody writes down what fixed an error. The transcript has it anyway: the command that failed, everything
done after it, and the moment the same command worked. Paste the error:

```
python "$HOME/.claude/skills/recall/scripts/recall.py" fixed "Error: Cannot find module 'express'"
```

```
Seen 1 time in 1 session, fixed 1 time.

1. 2026-01-01 10:03  the same error, fixed after 9 min
   error:   Error: Cannot find module 'express'
   failed:  ran node server.js
            and 1 more time after that
   then:    ran npm install express
   worked:  ran node server.js
   Claude:  "It runs now: express was missing from package.json."
   claude --resume 5f0c...
```

- Folders, line numbers and other numbers may differ. The same error in another file is the same error.
- "Fixed" means that the same command, or a wider one, worked later in that session. Other tests that pass
  do not count. An error that never went away is shown as such.
- When the same error turns up again later in that session, it was not fixed yet. When it turns up in a later
  session, the answer says so.
- It shows every change in between, so some steps had nothing to do with it. It is a record, not a proof.
- For a long error, use `fixed -` and give the text on stdin. `--all-projects` looks in every project.

`fixed --often` lists the errors that came back in the most sessions, each with its last fix. Those are
the ones worth a line in your `CLAUDE.md`.

Measured on 507 MB of made-up sessions: 2.5 seconds the first time, under a second after that.

`recall.py hook` answers the same question for Claude Code's
[PostToolUseFailure](https://code.claude.com/docs/en/hooks#posttoolusefailure) event, so Claude gets the earlier
fix together with the error. Nothing uses it unless you connect the two yourself. It only speaks when this
very error was fixed in an earlier session of the project, and is silent otherwise. With `--all-projects` it uses
every project, but then text from one project turns up in another.

## Two things it will not tell you

**It only knows what is still on disk.** Claude Code's transcripts get pruned. Check the oldest
`firstTs` in the cache before reading a miss as proof that something never happened; the answer may
simply predate the corpus.

**Without `--include-tools` it cannot see anything you did.** Commands, file reads and fetches live
in tool blocks, which the default extract drops. "Did I ever run X" returns a miss every time until
you pass the flag.

## Safety

Transcripts under `~/.claude/projects/` are treated as strictly read-only. The script never writes,
renames, or moves anything there, and the skill instructs Claude not to either.

## Tests

```
python -m unittest
```

Standard library only. The transcripts are made up and live in a temp folder; yours are not read.

## Privacy

Everything stays on your machine and nothing is sent anywhere. See [Privacy](PRIVACY.md) for exactly
what it reads and stores.

## Related

recall finds what a past session did. If you also want hooks that stop the current session from
force-pushing, pushing to the branch that deploys, or committing a live API key, the same author
sells the [Guardrails Kit for Claude Code](https://unstucked.dev/templates/claude-guardrails-kit/)
(€5). More fixes from the same setup are at [unstucked.dev](https://unstucked.dev/fixes/).

## Licence

MIT.
