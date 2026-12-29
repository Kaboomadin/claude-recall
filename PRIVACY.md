# Privacy

recall runs entirely on your own machine. The author collects nothing, and no data is sent anywhere.

## What it reads

The Claude Code session transcripts already on your disk, under `~/.claude/projects/` (or under
`CLAUDE_CONFIG_DIR`, if you set it; the index file below then goes there too). These can contain
anything you or Claude wrote in a session, including names, email addresses and other personal data.
The script only reads them. It never writes, renames or moves anything in that folder.

## What it stores

- An index file per project at `~/.claude/recall-cache/<slug>.json`, holding each session's id, title,
  first and last timestamps, and the transcript's path, size and modified time. A session without a title is listed by a short excerpt of its
  opening message.
- For `fixed` and `hook`, a second file per project at `~/.claude/recall-cache/<slug>.fixes.json`. It holds
  where in a transcript a command failed, when, and checksums of the words in the error. No error text or
  command is copied into it, though somebody could test whether a guessed word is in there.
- Plain-text extracts of up to three sessions per question, written to the folder you or Claude name with
  `--out`.

All of it stays on your machine until you delete them. Deleting `~/.claude/recall-cache/` removes the index files, and
the next run rebuilds them.

## What it sends

Nothing. The script uses only the Python standard library and makes no network connections. What Claude
does with an answer inside your session is governed by your Claude Code settings and Anthropic's own
privacy policy, not by this plugin.

If you connect `recall.py hook` to Claude Code, it gives Claude the part of an earlier session that shows how the
same error was fixed: the commands, the edits and a sentence of Claude's. That text then becomes part of the
current session.

## Contact

Open an issue at https://github.com/Kaboomadin/claude-recall/issues.
