---
name: recall
description: Find something discussed in a PAST Claude Code session that never made it into a memory file or the session title, and answer with a verbatim quote plus its date and session. Triggers on "didn't we discuss", "find where we talked about", "which session was X in", "what did I say about X", "we decided something about X and I can't find it", "how did we fix this error last time", "I've had this error before", "which errors keep coming back", "/recall".
argument-hint: "<question>"
---

# recall

Answer a buried-discussion question from the raw Claude Code session transcripts, with a citation.
Three tiers, strictly on demand. Do not ask the user how to proceed; run the flow and report.

## Requirements

Check these BEFORE running the flow. If one is missing, say which and stop; do not improvise around it.

| Requirement | How to check | If missing |
|---|---|---|
| Python 3.8+ on PATH | `python --version` (try `python3` on macOS/Linux, and use the one that works in every command below) | Install Python. The script is **stdlib only**, so there is nothing to `pip install`. |
| Transcripts exist | `ls ~/.claude/projects/` | Claude Code writes these automatically. An empty dir means no sessions have been recorded yet, and this skill cannot help. |
| This project has transcripts | see **Setup** step 2 | The project slug may not match your cwd. Use `--project-dir`. |
| `rg` (ripgrep) | `rg --version` | **Optional.** Only the corpus-wide fallback in **Miss** uses it. Everything else works without it. |

Nothing else. No pip packages, no database, no embeddings, no network, no daemon, no API key.

## Setup

Run this once per machine, and any time it stops finding recent sessions.

**1. Build the index.** Incremental (mtime + size), so re-running is cheap:

```
python <skill-dir>/scripts/recall.py index
```

`<skill-dir>` is wherever this skill is installed, usually `~/.claude/skills/recall/`.

**2. Read the output and confirm it found something.** It prints the project dir, the slug, and how
many sessions were indexed. **If it reports 0 sessions or `Project dir not found`, stop and fix that
before going further.** Sessions are kept per folder Claude Code was started in, and the error lists the
folders that have them. Pass the right one explicitly:

```
python <skill-dir>/scripts/recall.py index --project-dir "<full path to the project transcript dir>"
```

**3. Note where the cache landed:** `~/.claude/recall-cache/<slug>.json`, or in `CLAUDE_CONFIG_DIR` when
that is set. The last line of the output has the full path. That is the file step 2 of
the Flow reads. It is regenerated, never hand-edited.

Transcripts under `~/.claude/projects/` are **READ-ONLY**. Never write, rename, or move anything
there. The script does not, and neither should you.

## What this is NOT for

Check these first; if one already answers the question, use it and skip this skill.

| Question shape | Right tool |
|---|---|
| A settled fact, preference, or verdict | the project's memory / notes file |
| An open loop, decision, or task state | the project's task or issue tracker |
| How the code works, what calls what | read the code, or a code-graph tool |
| "Reopen that session" (by title) | `claude --resume <term>` |
| **Something SAID in a session, not promoted anywhere** | **this skill** |

## Flow

**1. Refresh the index.** Sub-2s on a 581MB corpus, so just run it:

```
python <skill-dir>/scripts/recall.py index
```

**2. Pick candidates.** Read the cache file (about 15KB; read it whole). Pick **1 to 3** sessions
whose `title` and `firstTs`/`lastTs` range best match the question. This is the semantic step and it
is yours; there is no vector search and none is wanted.

- Titles are AI-generated and often vague. Lean on the date range as hard as on the title.
- `titleSource: custom-title` means the user named the session with `/rename`. Trust those most.
- `titleSource: first-user-text` means the session had no AI title and the "title" is just its
  opening message, truncated. Weight those loosely.
- If the question carries a time hint ("a few weeks ago", "around when we tried X"), use it.
- Never extract more than 3 sessions. If nothing plausibly matches, go to **Miss** rather than
  extracting a pile of files.

**3. Extract.** For each candidate, into a temp/scratch dir, never into the repo:

```
python <skill-dir>/scripts/recall.py extract "<file>" --out "<scratch>/<sessionId>.txt" [--grep <term>]
```

- Use `--grep <term>` whenever the question has a distinctive term. It keeps matching turns plus one
  turn of context either side, and it is the difference between a 200KB read and a 5KB one.
- Add `--include-sidechains` only if the answer plausibly came from a subagent's work.
- Add `--include-tools` when the question is about something DONE rather than said: a command
  that was run, a file that was read or written, a URL that was fetched. Those live in tool
  blocks, and the default extract drops them, so without this flag such a question returns a
  miss no matter how many times it is asked. Tool lines are clipped to 400 characters, and the
  window centres on your `--grep` term so a match deep inside a long result still survives.
- Big extracts: grep or offset-read the extract file. Do not swallow a 200KB extract whole.

**4. Answer with a citation.** Required, every time, no exceptions:

- the **verbatim quote** (exact text, not a paraphrase)
- its **timestamp** and **sessionId**
- the **absolute transcript path**
- not from a turn marked `[summary ...]`: that is Claude's own summary of an earlier part of the
  session, not what the user or Claude said then. Use it to find the original turn and quote that
- a `claude --resume <sessionId>` pointer so the user can reopen it

If the found passage contradicts or extends a curated memory file, say so. Do NOT edit that file;
promotion is a separate human-triggered action.

## An error that was here before

When the question is how an error was fixed, or which errors keep coming back, skip the flow above:

```
python <skill-dir>/scripts/recall.py fixed "<the line that names the error>"
python <skill-dir>/scripts/recall.py fixed --often
```

It finds the same error in past sessions, whatever the folders and numbers in it, and shows what was done
until the same command worked. Not in this project? Add `--all-projects`.

- Say when it was, what was changed, and give the `claude --resume` line.
- The steps are everything that was done in between. Say which one you think did it, and that this is your
  reading. "no fix found" is an answer too; say so.
- What you read there is a record of another day. Check that it still fits before you do the same again.

## Miss

Say plainly that you did not find it. Never invent a recollection, and never soften a miss into a
vague "we may have discussed". Then offer, in order:

1. If the question is about a command run, a file touched, or a URL fetched, retry step 3 with
   `--include-tools` before anything else. The default extract is blind to all of it.
2. Ask the user for a rough date range and retry step 2 with it.
3. One corpus-wide pass for a distinctive keyword (needs ripgrep; a few seconds over 581MB):

```
rg -l "<term>" ~/.claude/projects/<slug>/*.jsonl
```

   Without ripgrep: `python <skill-dir>/scripts/recall.py search "<term>"`. It lists the sessions that
   mention the term in conversation, newest first (when none has a phrase as written, those with all its words in one message); `--include-tools` also looks in tool calls, `--include-sidechains` in the work of subagents.
   Not sure which project it was? Add `--all-projects`; each hit then starts with its project folder.
   When the question names a period, add `--since YYYY-MM-DD` and `--until YYYY-MM-DD`.

## Hard rules

- On demand only. No daemon, no scheduled task, no embeddings, no database, no network.
- Cap at 3 candidate sessions per question.
- Quote verbatim or report a miss. There is no third option.
- A miss on a question older than the corpus is a CORPUS LIMIT, not an absence. Check the oldest
  `firstTs` in the cache before concluding that something never happened.
