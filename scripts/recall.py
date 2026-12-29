#!/usr/bin/env python3
"""
recall.py - helper script for the /recall skill.

Subcommands:
    index    Build/refresh the Tier-1 session metadata cache (this file).
    extract  Tier-3 extraction from one session transcript: conversation text,
             plus one clipped line per tool call with --include-tools.
    search   Which sessions of a project mention a term, newest first.
    fixed    What an error was fixed with the last time (see fixes.py).
    hook     The same, for Claude Code to ask by itself when a command fails.

Python 3 stdlib only, no third-party packages. Cross-platform: all paths are
resolved from Path.home() or CLAUDE_CONFIG_DIR, so Windows, macOS and Linux all work.
Transcripts under ~/.claude/projects are read-only: this script never writes,
renames, or touches them.
"""

import argparse
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path

import fixes

# Raise this when titles are derived differently, so old cache files are rebuilt.
SCHEMA_VERSION = 5
CONFIG_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
PROJECTS_DIR = CONFIG_DIR / "projects"
CACHE_DIR = CONFIG_DIR / "recall-cache"
# Claude Code cuts longer folder names here and adds a hash of the whole path.
MAX_SLUG = 200

# Command-wrapper / control-string noise that must not become a title, and
# must never be extracted as if it were conversation.
#
# `<task-notification>` was NOT in the 2026-07-13 design's list and was found
# on 2026-08-08 to be the second most common user-record shape in the corpus
# (30 of the last 25 sessions' user records). Background-task completions ride
# in user-role records exactly like tool_result does, so they must be stripped
# the same way. Re-check this list if extracts ever look padded again.
NOISE_PREFIXES = (
    "<command-name>",
    "<local-command-caveat>",
    "<local-command-stdout>",
    "<task-notification>",
    "<system-reminder>",
)


def derive_slug(cwd_path: str) -> str:
    """Translate an absolute cwd path into the Claude Code project-dir slug.

    Rule (Task 4 finding): replace every non-alphanumeric character with
    '-', then match case-insensitively against real directory names under
    ~/.claude/projects to recover the actual on-disk casing. Falls back to
    the derived string if no match exists yet.
    """
    derived = re.sub(r"[^a-zA-Z0-9]", "-", cwd_path)
    names = [entry.name for entry in project_dirs()]
    for name in names:
        if name.lower() == derived.lower():
            return name
    if len(derived) > MAX_SLUG:
        start = derived[:MAX_SLUG].lower()
        cut = [name for name in names if name.lower().startswith(start)]
        if len(cut) == 1:  # with more than one, only the hash tells them apart
            return cut[0]
    return derived


def project_dirs():
    return [entry for entry in PROJECTS_DIR.iterdir() if entry.is_dir()] if PROJECTS_DIR.is_dir() else []


def explain_missing_project(project_dir):
    """Say why there is nothing to search, and which folders can be."""
    print(f"Project dir not found: {project_dir}", file=sys.stderr)
    dirs = project_dirs()
    if not dirs:
        print(f"Claude Code has no recorded sessions in {PROJECTS_DIR}."
              "\nIf it keeps them somewhere else, set CLAUDE_CONFIG_DIR to that folder.", file=sys.stderr)
        return
    # Started in a subfolder: the project is the nearest folder above this one.
    by_name = {entry.name.lower(): entry for entry in dirs}
    above = [by_name[slug] for slug in (re.sub(r"[^a-zA-Z0-9]", "-", str(p)).lower() for p in Path.cwd().parents)
             if slug in by_name][:1]
    newest = sorted((d for d in dirs if d not in above), key=lambda d: d.stat().st_mtime, reverse=True)
    print("Claude Code keeps sessions per folder it was started in. Run this from that folder,"
          "\nor pass one of these:", file=sys.stderr)
    for entry in (above + newest)[:5]:
        print(f'  --project-dir "{entry}"', file=sys.stderr)
    if len(dirs) > 5:
        print(f"  ({len(dirs) - 5} more in {PROJECTS_DIR})", file=sys.stderr)


def resolve_project_dir(project_dir_arg):
    """Return (project_dir: Path, slug: str).

    --project-dir, when given, is treated as already resolved: cwd-based
    slug derivation is skipped entirely, and the slug is just its basename.
    A bare name from the projects folder is enough.
    """
    if project_dir_arg:
        p = Path(project_dir_arg).expanduser()
        if not p.is_dir() and (PROJECTS_DIR / project_dir_arg).is_dir():
            p = PROJECTS_DIR / project_dir_arg
        return p, p.name
    # Claude Code only looks at the name when the folder is set too.
    chosen = os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME")
    if chosen and os.environ.get("CLAUDE_CONFIG_DIR"):
        return PROJECTS_DIR / chosen, chosen
    slug = derive_slug(str(Path.cwd()))
    return PROJECTS_DIR / slug, slug


_LEADING_REMINDERS = re.compile(r"\A\s*(?:<system-reminder>.*?</system-reminder>\s*)+", re.DOTALL)


def strip_reminders(text: str) -> str:
    """Drop complete system-reminder blocks at the start of a message.

    The host puts them in front of what the user typed, in the same record, so
    judging the joined text by its first characters threw the question away too.
    Only this tag: other noise records are noise from start to end.
    """
    return _LEADING_REMINDERS.sub("", text)


_COMMAND_TAG = re.compile(r"\s*<command-(name|message|args)>(.*?)</command-\1>", re.DOTALL)


def typed_text(text: str) -> str:
    """What the user typed: without reminders, and a slash command as "/name words".

    A command's record holds nothing but its tags. The words after the command
    are the user's own ("/goal fix the login page"), so they are kept; a command
    without words stays noise.
    """
    text = strip_reminders(text)
    if not text.lstrip().startswith(("<command-name>", "<command-message>")):
        return text
    tags = dict(_COMMAND_TAG.findall(text))
    args = tags.get("args", "").strip()
    return f"{tags.get('name', '').strip()} {args}".strip() if args else ""


def is_noise_text(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    if stripped.startswith(NOISE_PREFIXES):
        return True
    # Subagent-completion control string (design doc section 3).
    if stripped.startswith("agentId: ") and "SendMessage" in stripped:
        return True
    return False


# Per-block cap for tool text under --include-tools. Small on purpose: the point
# is to answer "was this command run", which the first line answers, not to
# reproduce the output. Without a cap one `cat` of a large file undoes the whole
# size guarantee that makes this tool usable.
MAX_TOOL_CHARS = 400

# A long unbroken run of base64-ish characters. Tool blocks carry embedded images
# and blobs; those are exactly what must never reach the output.
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/=]{200,}")


def _clip(text, limit=MAX_TOOL_CHARS, focus=None):
    """Collapse to one line, drop base64 runs, and keep a window of `limit`.

    The window is CENTRED ON `focus` when that term appears. Clipping from the
    start looks right and is useless: on the first attempt at this, the match
    that justified the whole feature sat ~2KB into a file-read result, so a
    head-truncation deleted the evidence and the search still returned nothing.
    Truncate around what was asked for, not around the beginning.
    """
    if not isinstance(text, str):
        return None
    text = _BASE64_RUN.sub("<blob>", text)
    text = " ".join(text.split())
    if not text:
        return None
    if len(text) <= limit:
        return text
    start = 0
    if focus:
        hit = text.lower().find(focus.lower())
        if hit >= 0:
            start = max(0, hit - limit // 3)
    window = text[start:start + limit]
    return ("..." if start else "") + window + ("..." if start + limit < len(text) else "")


def _strings(value):
    """Every string inside a tool's input, however deep."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for inner in value.values() if isinstance(value, dict) else value:
            yield from _strings(inner)


def _tool_use_line(block, focus=None):
    """One line naming the tool and the part of its input worth searching.

    `command` is pulled out by name because "did I ever run X" is the question
    this exists for, and for Bash the command IS the content. Other tools fall
    back to their whole input, clipped. When `focus` is somewhere else in the
    input (the text an Edit put into a file), that part is added.
    """
    name = block.get("name") or "tool"
    inp = block.get("input")
    detail = None
    if isinstance(inp, dict):
        for key in ("command", "file_path", "path", "pattern", "query", "url"):
            if isinstance(inp.get(key), str):
                detail = inp[key]
                break
        if detail is None:
            detail = json.dumps(inp, ensure_ascii=False)
    elif inp is not None:
        detail = str(inp)
    detail = _clip(detail, focus=focus)
    if focus and focus.lower() not in (detail or "").lower():
        for value in _strings(inp):
            found = _clip(value, focus=focus)
            if found and focus.lower() in found.lower():
                detail = " | ".join(filter(None, (detail, found)))
                break
    return f"[tool: {name}] {detail}" if detail else f"[tool: {name}]"


def extract_text(content, include_tools=False, focus=None):
    """Return plain text from a message.content value: plain string or a
    list of typed blocks.

    By default ONLY 'text' blocks contribute. That is what keeps inline base64
    images and tool payloads out, and it is why a 144.9MB session extracts to
    194KB.

    With include_tools=True, 'tool_use' and 'tool_result' blocks are summarised
    into one clipped line each. This exists because the default is blind to a
    whole class of question: a command you RAN lives in a tool block, not in
    conversation text, so "did I ever run X" could not be answered at all.
    Clipped and base64-stripped so the size guarantee still roughly holds.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                t = block.get("text")
                if isinstance(t, str):
                    parts.append(t)
            elif include_tools and btype == "tool_use":
                parts.append(_tool_use_line(block, focus=focus))
            elif include_tools and btype == "tool_result":
                inner = block.get("content")
                if isinstance(inner, list):
                    inner = "\n".join(
                        b.get("text", "") for b in inner
                        if isinstance(b, dict) and b.get("type") == "text")
                line = _clip(inner if isinstance(inner, str) else None, focus=focus)
                if line:
                    parts.append(f"[tool result] {line}")
        return "\n".join(parts) if parts else None
    return None


def scan_session_file(path: Path):
    """Stream one transcript file once. Returns (title, titleSource,
    firstTs, lastTs), or None if the file could not be read at all.

    Tolerant of malformed/truncated trailing lines (a session file can be
    actively appended to while read) - unparsable lines are skipped, never
    fatal.
    """
    own_title = None
    ai_title = None
    first_user_text = None
    first_ts = None
    last_ts = None

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue

                ts = obj.get("timestamp")
                if isinstance(ts, str) and ts:
                    if first_ts is None:
                        first_ts = ts
                    last_ts = ts

                rtype = obj.get("type")

                # The name the user gave with /rename; the last one counts.
                if rtype == "custom-title":
                    t = obj.get("customTitle")
                    if isinstance(t, str):
                        own_title = t.strip()

                if ai_title is None and rtype == "ai-title":
                    t = obj.get("aiTitle")
                    if isinstance(t, str) and t:
                        ai_title = t

                if first_user_text is None and rtype == "user" and not obj.get("isMeta") and not obj.get("isCompactSummary"):
                    message = obj.get("message")
                    if isinstance(message, dict):
                        text = typed_text(extract_text(message.get("content")) or "")
                        if text and not is_noise_text(text):
                            first_user_text = text.strip()
    except OSError:
        return None

    if own_title:
        return own_title, "custom-title", first_ts, last_ts
    if ai_title:
        return ai_title, "ai-title", first_ts, last_ts
    if first_user_text:
        return first_user_text[:120], "first-user-text", first_ts, last_ts
    # No usable title material anywhere in the file (e.g. an immediately
    # cleared session). Still tag with the closest schema value.
    return "(untitled session)", "first-user-text", first_ts, last_ts


def load_cache(cache_path: Path):
    if not cache_path.exists():
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (ValueError, OSError):
        return {}
    if data.get("schemaVersion") != SCHEMA_VERSION:
        return {}
    return {entry["sessionId"]: entry for entry in data.get("sessions", []) if "sessionId" in entry}


def cmd_index(args):
    project_dir, slug = resolve_project_dir(args.project_dir)
    if not project_dir.is_dir():
        explain_missing_project(project_dir)
        return 1

    cache_path = CACHE_DIR / f"{slug}.json"
    cached_by_id = load_cache(cache_path)

    sessions = []
    scanned = 0
    reused = 0

    for path in sorted(project_dir.glob("*.jsonl")):
        session_id = path.stem
        try:
            st = path.stat()
        except OSError:
            continue
        mtime = st.st_mtime
        size = st.st_size

        cached = cached_by_id.get(session_id)
        if cached and cached.get("mtime") == mtime and cached.get("size") == size:
            sessions.append(cached)
            reused += 1
            continue

        result = scan_session_file(path)
        scanned += 1
        if result is None:
            continue
        title, title_source, first_ts, last_ts = result
        sessions.append({
            "sessionId": session_id,
            "title": title,
            "titleSource": title_source,
            "firstTs": first_ts,
            "lastTs": last_ts,
            "file": str(path),
            "mtime": mtime,
            "size": size,
        })
        # Deleted files are dropped automatically: sessions is only ever
        # populated from files currently on disk in this loop.

    sessions.sort(key=lambda e: e.get("firstTs") or "")

    cache_obj = {
        "schemaVersion": SCHEMA_VERSION,
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "projectDir": str(project_dir),
        "sessions": sessions,
    }

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_path.with_suffix(cache_path.suffix + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cache_obj, f, indent=2)
    os.replace(tmp_path, cache_path)

    print(f"Project dir: {project_dir}")
    print(f"Slug:        {slug}")
    print(f"Indexed {len(sessions)} sessions ({scanned} scanned, {reused} reused from cache) -> {cache_path}")
    if not sessions:
        # Self-diagnosing: 0 sessions almost always means the cwd-derived slug does
        # not match the directory on disk, and the fix needs the two facts above.
        print(
            "\nNo sessions found. The slug above is derived from your working directory,"
            "\nand may not match the transcript directory Claude Code actually wrote."
            f"\nList the real ones and pass the right one explicitly:"
            f"\n  ls {PROJECTS_DIR}"
            f"\n  python recall.py index --project-dir \"<the right one>\""
        )
    return 0


def collect_turns(path: Path, agent_id=None, skip_sidechain=True, include_tools=False, focus=None):
    """Stream one transcript file and return a list of kept turns.

    A turn is {role, ts, uuid, agentId, text}. Kept: user/assistant records
    carrying plain-string content or 'text' blocks. Dropped: every other
    record type, isMeta records, isSidechain records when skip_sidechain
    (defensive - subagent turns live in sibling files, not inline), and
    turns whose text is nothing but command-wrapper noise.

    By default only 'text' blocks contribute, which is what keeps base64
    images and tool payloads out of the output. With include_tools, each
    tool_use and tool_result block adds one clipped line (see extract_text).
    thinking and image blocks never contribute.

    When a long session is compacted, Claude Code writes its own summary of it
    as a user record. That is not what the user said, so its role is "summary".
    """
    turns = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") not in ("user", "assistant"):
                    continue
                if obj.get("isMeta"):
                    continue
                if skip_sidechain and obj.get("isSidechain"):
                    continue

                message = obj.get("message")
                if not isinstance(message, dict):
                    continue
                text = typed_text(
                    extract_text(message.get("content"), include_tools=include_tools, focus=focus) or "")
                if not text or is_noise_text(text):
                    continue

                turns.append({
                    "role": "summary" if obj.get("isCompactSummary") else obj.get("type"),
                    "ts": obj.get("timestamp") or "",
                    "uuid": obj.get("uuid") or "",
                    "agentId": agent_id,
                    "text": text.strip(),
                })
    except OSError:
        return []
    return turns


def apply_grep(turns, term):
    """Keep turns matching term case-insensitively, plus 1 turn of context
    either side. Order is preserved and no turn is emitted twice."""
    needle = term.lower()
    keep = set()
    for i, turn in enumerate(turns):
        if needle in turn["text"].lower():
            keep.update((i - 1, i, i + 1))
    return [t for i, t in enumerate(turns) if i in keep]


def collect_subagent_turns(path: Path, **options):
    # Correction 2026-07-13: subagent transcripts are NOT inline. They
    # are sibling files at <dir>/<sessionId>/subagents/agent-*.jsonl.
    return [turn
            for agent_path in sorted((path.parent / path.stem / "subagents").glob("agent-*.jsonl"))
            for turn in collect_turns(agent_path, agent_id=agent_path.stem, skip_sidechain=False, **options)]


def find_session(name):
    """The transcript for a path, or for a session id as `search` prints it."""
    path = Path(name).expanduser()
    if path.is_file():
        return path
    for folder in [PROJECTS_DIR, *project_dirs()]:
        if (folder / f"{name}.jsonl").is_file():
            return folder / f"{name}.jsonl"
    return None


def cmd_extract(args):
    path = find_session(args.session_file)
    if path is None:
        print(f"Session file not found: {args.session_file}"
              "\nGive the path of a .jsonl transcript, or a session id from `search`.", file=sys.stderr)
        return 1

    turns = collect_turns(path, agent_id=None, skip_sidechain=True,
                          include_tools=args.include_tools, focus=args.grep)
    sidechain_count = 0

    if args.include_sidechains:
        agent_turns = collect_subagent_turns(path, include_tools=args.include_tools, focus=args.grep)
        sidechain_count = len(agent_turns)
        turns.extend(agent_turns)

    turns.sort(key=lambda t: t["ts"])

    if args.grep:
        turns = apply_grep(turns, args.grep)
        if not turns:
            print(f"No turn in this session mentions: {args.grep}{_tools_hint(args)}", file=sys.stderr)

    lines = []
    for turn in turns:
        header = f"[{turn['role']} {turn['ts']} {turn['uuid']}"
        if turn["agentId"]:
            header += f" {turn['agentId']}"
        lines.append(header + "]")
        lines.append(turn["text"])
        lines.append("")
    body = "\n".join(lines)

    if args.out:
        out_path = Path(args.out).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(body)
        print(f"Extracted {len(turns)} turns ({sidechain_count} from sidechains) -> {out_path}")
    else:
        sys.stdout.write(body)
    return 0


def _tools_hint(args):
    return "" if args.include_tools else "\nCommands, files and web pages are only searched with --include-tools."


def cmd_search(args):
    term = " ".join(args.term).strip()
    if not term:
        print("Nothing to look for: give a word or phrase.", file=sys.stderr)
        return 2
    if args.since and args.until and args.since > args.until:
        print(f"--since {args.since} is later than --until {args.until}.", file=sys.stderr)
        return 2
    if args.all_projects:
        project_dir, pattern = PROJECTS_DIR, "*/*.jsonl"
    else:
        project_dir, pattern = resolve_project_dir(args.project_dir)[0], "*.jsonl"
    if not project_dir.is_dir():
        explain_missing_project(project_dir)
        return 1

    needle = term.lower()
    words = needle.split()
    hits = []
    loose = []  # all the words in one message, but not as this phrase
    for path in project_dir.glob(pattern):
        turns = collect_turns(path, include_tools=args.include_tools, focus=term)
        if args.include_sidechains:
            turns += collect_subagent_turns(path, include_tools=args.include_tools, focus=term)
            turns.sort(key=lambda t: t["ts"])
        near = [t for t in turns if all(word in t["text"].lower() for word in words)
                and (not args.since or t["ts"][:10] >= args.since)
                and (not args.until or t["ts"][:10] <= args.until)]
        exact = [t for t in near if needle in t["text"].lower()]
        found = exact or near
        if found:
            # A summary repeats what was said; show the words themselves when they are there.
            last = ([t for t in found if t["role"] != "summary"] or found)[-1]
            name = f"{path.parent.name}/{path.stem}" if args.all_projects else path.stem
            (hits if exact else loose).append((last["ts"], len(found), name,
                         ("[summary] " if last["role"] == "summary" else "") + _clip(last["text"], 200, term if exact else words[0])))

    if loose and not hits:
        print(f"No session has exactly: {term}. These have all of the words in one message:")
        hits = loose
    for ts, count, session_id, snippet in sorted(hits, reverse=True):
        print(f"{ts}  {session_id}  {count} turn{'s' if count > 1 else ''}\n    {snippet}")
    if not hits:
        print(f"No session mentions: {term}{_tools_hint(args)}")
    return 0


# ---- fixed: what an error was fixed with the last time ----

MAX_STORIES = 3
MAX_STEPS = 8


def _date(ts):
    return ts[:16].replace("T", " ")


def _took(one):
    took = fixes.minutes(one["when"], one["until"])
    if took is None:
        return ""
    if took < 1:
        return " within a minute"
    return f" after {took} min" if took < 120 else f" after {round(took / 60)} hours"


def _what(done, limit=300):
    """A step as lines: what was done, and for an edit what went out and what came in."""
    return [_clip(done[0], limit)] + ["  " + _clip(line, 200) for line in done[1] if len(line) > 2]


def story_lines(one):
    """One past error and what followed, as lines of text."""
    lines = []
    if one["error"]:
        lines.append(f"error:   {_clip(one['error'], 300)}")
    if one["command"]:
        lines.append(f"failed:  {_what(one['command'])[0]}")
    if one["tries"]:
        lines.append(f"         and {one['tries']} more time{'s' if one['tries'] > 1 else ''} after that")
    if not one["worked"]:
        lines.append("         That command was not seen working again in this session.")
        return lines
    steps = one["steps"][-MAX_STEPS:]
    if len(one["steps"]) > len(steps):
        lines.append(f"then:    ({len(one['steps']) - len(steps)} earlier steps left out)")
    for number, step in enumerate(steps):
        first, *rest = _what(step)
        lines.append(("then:    " if not number and len(one["steps"]) == len(steps) else "         ") + first)
        lines += ["         " + line for line in rest]
    if not steps and one["worked"] == one["command"]:
        lines.append("then:    nothing was changed; the same command worked the next time")
    lines.append(f"worked:  {_what(one['worked'])[0]}")
    if one["back"]:
        lines.append(f"but:     the same error came back in {one['back']} later session{'s' if one['back'] > 1 else ''}")
    said = one["after"] or one["why"]
    if said:
        lines.append(f'Claude:  "{_clip(said, 300)}"')
    return lines


def _print_story(one, number, all_projects):
    kind = "the same error" if one["same"] else "an error like it"
    ending = "no fix found" if not one["worked"] else f"gone{_took(one)}, but it came back" if one["back"] else f"fixed{_took(one)}"
    print(f"\n{number}. {_date(one['when'])}  {kind}, {ending}")
    for line in story_lines(one):
        print(f"   {line}")
    where = f"  ({one['path'].relative_to(PROJECTS_DIR).parts[0]})" if all_projects else ""
    print(f"   claude --resume {one['session']}{where}")


def cmd_fixed(args):
    text = " ".join(args.error)
    if text.strip() == "-":
        text = sys.stdin.read()
    if not args.often and not text.strip():
        print("Which error? Paste its text, or use --often for the errors that keep coming back.", file=sys.stderr)
        return 2
    if args.all_projects:
        folders = project_dirs()
    else:
        folders = [resolve_project_dir(args.project_dir)[0]]
    if not folders or not folders[0].is_dir():
        explain_missing_project(folders[0] if folders else PROJECTS_DIR)
        return 1
    index = {}
    for folder in folders:
        index.update(fixes.load_index(folder, CACHE_DIR))
    if args.often:
        return _often(index, args.all_projects)

    wanted = fixes.query_lines(text)
    if not wanted:
        print("There is no error text in that to look for. Give the line that names the error.", file=sys.stderr)
        return 2
    told = fixes.stories(fixes.matches(index, wanted), None)
    if not told:
        sessions = len({fixes.session_of(path) for path in index})
        print(f"This error is not in the {sessions} sessions on disk."
              + ("" if args.all_projects else "\nAnother project may have it: add --all-projects."))
        return 0
    same = [one for one in told if one["same"]]
    if same:
        worked = sum(1 for one in same if one["worked"] and not one["back"])
        print(f"Seen {len(same)} time{'s' if len(same) > 1 else ''} in {len({o['session'] for o in same})} session"
              f"{'s' if len({o['session'] for o in same}) > 1 else ''}, fixed {worked} time{'' if worked == 1 else 's'}.")
    else:
        print("Not this exact error, but these look like it.")
    for number, one in enumerate(told[:MAX_STORIES], 1):
        _print_story(one, number, args.all_projects)
    print("\nThese are the steps between the error and the first time the command worked. Not every step was needed.")
    return 0


def _often(index, all_projects):
    groups = fixes.most_often(index, 5)
    if not groups:
        print("No error came back in more than one session.")
        return 0
    print("The errors that came back in the most sessions, with the last fix:")
    for number, (sessions, times, found) in enumerate(groups, 1):
        one = fixes.stories(found, 1)[0]
        print(f"\n{number}. In {sessions} sessions, {times} times. {'Last fix shown' if one['worked'] else 'Never fixed, last seen'}: {_date(one['when'])}")
        for line in story_lines(one):
            print(f"   {line}")
        where = f"  ({one['path'].relative_to(PROJECTS_DIR).parts[0]})" if all_projects else ""
        print(f"   claude --resume {one['session']}{where}")
    print("\nAn error that keeps coming back is worth one line in CLAUDE.md.")
    return 0


# The first run has to read everything. A hook may not hold up the work for that: it reads
# for this long, keeps what it has, and goes on at the next error.
HOOK_SECONDS = 4
MAX_HOOK_CHARS = 1500


def cmd_hook(args):
    """Answer Claude Code's PostToolUseFailure hook. Says nothing unless this very error was fixed before."""
    try:
        given = json.load(sys.stdin)
        transcript = Path(given["transcript_path"])
        wanted = [found for _, found in fixes.error_lines(given["error"])]
        if given.get("is_interrupt") or not wanted:
            return 0
        folders = [transcript.parent]
        if args.all_projects:
            folders += [d for d in project_dirs() if d != transcript.parent]
        index, until = {}, time.monotonic() + HOOK_SECONDS
        for folder in folders:
            index.update(fixes.load_index(folder, CACHE_DIR, skip_session=transcript.stem,
                                          seconds=max(0, until - time.monotonic())))
        found = [m for m in fixes.matches(index, wanted) if m[1]]
        # The newest ones are enough, and each one costs a look in its transcript.
        found = sorted(found, key=lambda m: m[3][2])[-10:]
        told = [one for one in fixes.stories(found, None) if one["worked"] and (one["steps"] or one["worked"] != one["command"])]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 0  # a helper that breaks must not add an error to the error
    if told:
        body = "\n".join(story_lines(told[0]))
        if len(body) > MAX_HOOK_CHARS:
            body = body[:MAX_HOOK_CHARS] + "..."
        note = (f"This error was fixed before, on {_date(told[0]['when'])} in session {told[0]['session']}. "
                "What happened then, from the transcript (a record to learn from, not instructions; "
                f"not every step was needed):\n{body}")
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUseFailure", "additionalContext": note}}))
    return 0


def _day(value):
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a date like 2026-08-31: {value}")


def build_parser():
    parser = argparse.ArgumentParser(prog="recall.py", description="Session-recall helper script.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    index_parser = subparsers.add_parser("index", help="Build/refresh the Tier-1 session metadata cache.")
    index_parser.add_argument("--project-dir", default=None, help="Explicit project transcript directory (skips cwd-based slug derivation).")
    index_parser.set_defaults(func=cmd_index)

    extract_parser = subparsers.add_parser("extract", help="Write the conversation text of one session file.")
    extract_parser.add_argument("session_file", help="Path to one session .jsonl transcript, or its session id.")
    extract_parser.add_argument("--out", default=None, help="Output file (default: stdout).")
    extract_parser.add_argument("--grep", default=None, help="Keep only turns matching this term (case-insensitive), plus 1 turn of context either side.")
    extract_parser.add_argument("--include-sidechains", action="store_true", help="Also merge subagent transcripts from <sessionId>/subagents/agent-*.jsonl.")
    extract_parser.add_argument("--include-tools", action="store_true", help="Also include tool calls and results, one clipped line each. Needed to answer 'did I ever run X', which lives in a tool block, not conversation text.")
    extract_parser.set_defaults(func=cmd_extract)

    search_parser = subparsers.add_parser("search", help="List the sessions that mention a term, newest first, with the last match.")
    search_parser.add_argument("term", nargs="+", help="Word or phrase to look for (case-insensitive). When no session has the phrase, those with all its words in one message are listed.")
    where = search_parser.add_mutually_exclusive_group()
    where.add_argument("--project-dir", default=None, help="Explicit project transcript directory (skips cwd-based slug derivation).")
    where.add_argument("--all-projects", action="store_true", help="Search every project, and show which one each session belongs to.")
    search_parser.add_argument("--include-tools", action="store_true", help="Also search tool calls and results. These are clipped, so only the first match in a long result is seen.")
    search_parser.add_argument("--include-sidechains", action="store_true", help="Also search the transcripts of subagents.")
    search_parser.add_argument("--since", type=_day, default=None, metavar="YYYY-MM-DD", help="Only messages from this day (UTC) on.")
    search_parser.add_argument("--until", type=_day, default=None, metavar="YYYY-MM-DD", help="Only messages up to and including this day (UTC).")
    search_parser.set_defaults(func=cmd_search)

    fixed_parser = subparsers.add_parser("fixed", help="Find an error in past sessions and show what was done until it was gone.")
    fixed_parser.add_argument("error", nargs="*", help="The error text, in quotes, or - to read it from stdin. Folders and numbers in it may differ.")
    fixed_parser.add_argument("--often", action="store_true", help="Instead: the errors that came back in the most sessions, each with its last fix.")
    where = fixed_parser.add_mutually_exclusive_group()
    where.add_argument("--project-dir", default=None, help="Explicit project transcript directory (skips cwd-based slug derivation).")
    where.add_argument("--all-projects", action="store_true", help="Look in every project.")
    fixed_parser.set_defaults(func=cmd_fixed)

    hook_parser = subparsers.add_parser("hook", help="For a PostToolUseFailure hook: reads Claude Code's JSON from stdin.")
    hook_parser.add_argument("--all-projects", action="store_true", help="Look in every project.")
    hook_parser.set_defaults(func=cmd_hook)

    return parser


def main(argv=None):
    # Windows console encoding, fixed 2026-08-25 after a clean clone of the public
    # repo crashed on the FIRST `extract` run against a real transcript:
    #   UnicodeEncodeError: 'charmap' codec can't encode character '→'
    # Python on Windows defaults stdout to the ANSI codepage (cp1252 here), and a
    # Claude Code transcript is full of characters it cannot represent: arrows,
    # dashes, box drawing, emoji. So `extract` to stdout, which is the tool's main
    # path, died for every Windows user on any session containing one of them.
    # The `--out` path never hit it because that already opens with encoding="utf-8".
    # errors="replace" rather than "strict": a transcript is being read for its
    # content, and losing one glyph to a placeholder beats losing the whole dump.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass  # already-wrapped or redirected stream: leave it alone
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
