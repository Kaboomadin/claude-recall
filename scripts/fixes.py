"""
fixes.py - finds an error in past sessions, and what happened until it was gone.

Used by recall.py (`fixed` and `hook`). Nobody writes down what fixed an error, but
the transcript has it: the command that failed, everything done after it, and the
moment the same command worked. This file finds those three.

An error is recognised by its words, without folders, line numbers and other numbers,
so the same error in another file or on another day is still the same error. The index
holds those words as checksums plus the place in the transcript, so no error text or
command is stored a second time. What is shown is read from the transcript itself.
"""

import datetime
import json
import math
import os
import re
import time
import zlib
from pathlib import Path

INDEX_VERSION = 2
MAX_LINES = 8          # error lines kept per failure
MAX_CALLS = 300        # how far to look for the moment it worked
MAX_RECORD = 2_000_000  # longer lines are pictures and whole files
ALIKE = 0.6

SHELLS = ("Bash", "PowerShell")
# Tools that only look. They are not steps towards a fix.
LOOKING = {"Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch", "TodoWrite", "ToolSearch", "Skill",
           "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "TaskOutput", "BashOutput", "AskUserQuestion"}
LOOKING_PROGRAMS = {
    "cd", "echo", "printf", "ls", "dir", "cat", "head", "tail", "less", "grep", "rg", "sed", "awk", "find", "wc", "sort",
    "uniq", "cut", "tr", "jq", "diff", "which", "where", "pwd", "sleep", "true", "date", "tee", "export", "set", "test", "[",
    "for", "while", "until", "case", "esac", "done", "fi", "in", "function", "read", "break", "continue", "local", "exit",
    "type", "get-content", "get-childitem", "select-string", "select-object", "write-output", "set-location"}
LOOKING_GIT = {"status", "log", "diff", "show", "blame", "grep", "branch", "rev-parse", "ls-files"}
# Without a file these run whatever is typed in the command, so two of them are the same only with the same text.
INTERPRETERS = {"python", "py", "node", "deno", "bun", "ruby", "perl", "php", "bash", "sh", "zsh", "pwsh", "powershell"}
WRAPPERS = {"sudo", "time", "nice", "timeout", "nohup", "exec", "env", "command", "then", "do", "else", "if", "!", "&"}

# Answers of the user or of the host, not of the tool.
NOT_A_FAILURE = ("The user doesn't want", "[Request interrupted", "Permission ", "User rejected", "Claude requested permission",
                 "<tool_use_error>", "Cancelled:")

ERRORISH = re.compile(
    r"error|exception|fail|fatal|panic|cannot|can't|could not|couldn't|unable|denied|refused|not found|no such|missing"
    r"|invalid|undefined|unexpected|unresolved|unknown|unsupported|already in use|timed? ?out|not recognized|conflict|must ", re.I)
# In a command that ended well (often because of `| tail`), only lines nobody writes by accident count.
SURELY = re.compile(r"^\s*(?:\w+\.)*\w*(?:Error|Exception)\b.{0,40}:\s|^\s*(?:fatal|error|panic)(?:\[\w+\])?:\s|npm ERR!|npm error|error TS\d+", re.M)
NO_ERRORS = re.compile(r"\b(?:0|no) (?:errors?|failures?|failed)\b|\b(?:errors?|failures?|failed)\s*[:=]\s*0\b", re.I)

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_PATH = re.compile(r"(?:\b[A-Za-z]:)?[\w.@~+-]*(?:[\\/]+[\w.@+%-]+)+[\\/]*")
_HTTP = re.compile(r"\b(status|http|code|error)(\W{1,3})([45]\d\d)\b", re.I)
_HASH = re.compile(r"\b(?=[a-f]*\d)[0-9a-f]{7,}\b|\b0x[0-9a-f]+\b", re.I)
_WORD = re.compile(r"[^\W\d][\w$@-]*(?:\.[\w$@-]+)*")
_CODE = re.compile(r"\bE[A-Z]{4,}\b|\b[A-Z]{1,6}-?\d{3,}\b")
DULL = set("""error errors err failed failure fail fatal exception warning command exit code line column at the a an to of in is
was were on for and or with not no be it its this that by from as has have had did does do you your are i if e""".split())


def words(line):
    """The words that make this error this error: no folders, no numbers, no filler."""
    line = _HTTP.sub(r"\1\2http\3", _ANSI.sub("", line)[:600])
    line = _PATH.sub(lambda m: " " + re.split(r"[\\/]+", m.group().rstrip("\\/"))[-1] + " ", line)
    return {w.lower() for w in _WORD.findall(_HASH.sub(" ", line))} - DULL


def says_enough(line, found):
    """"Tests failed" and "AssertionError" are in every session. Two real words, or a code, are needed."""
    return len(found) >= 2 or bool(found and _CODE.search(line))


def error_lines(text):
    """[(line, words)] for the lines of a failure that name the error; the first and the last ones."""
    lines = [line.strip() for line in text.splitlines() if line.strip() and not re.match(r"\s*Exit code \d+\s*$", line)]
    # Nothing that looks like an error (another language, say): then the end of the output.
    named = [line for line in lines if ERRORISH.search(line) and not NO_ERRORS.search(line)] or lines[-3:]
    found, seen = [], set()
    for line in named:
        these = words(line)
        if says_enough(line, these) and frozenset(these) not in seen:
            seen.add(frozenset(these))
            found.append((line, these))
    half = MAX_LINES // 2
    return found if len(found) <= MAX_LINES else found[:half] + found[-half:]


def mark(found):
    return sorted(zlib.crc32(word.encode("utf-8")) for word in found)


# ---- what a tool call was ----

def _last(path):
    return re.split(r"[\\/]", path.strip("\"'"))[-1]


def segments(command):
    """The programs a shell line starts, each as its words, without variables and wrappers."""
    for part in re.split(r"&&|\|\||[;\n|(){}]", command.split("<<")[0]):
        parts = part.split()
        while parts and (parts[0].lower() in WRAPPERS or re.match(r"\w+=|\$\w+|-|\d+[smh]?$", parts[0])):
            parts.pop(0)
        if parts:
            parts[0] = _last(parts[0]).lower()
            parts[0] = re.sub(r"\.(exe|cmd|bat)$", "", re.sub(r"^python3$", "python", parts[0]))
            yield parts


def only_looks(parts):
    return parts[0] in LOOKING_PROGRAMS or (parts[0] == "git" and any(w in LOOKING_GIT for w in parts[1:4]))


def keys(name, given):
    """What was run, as [(program, its words)], without flags, folders, output files and quoted sentences."""
    given = given if isinstance(given, dict) else {}
    if name not in SHELLS:
        target = given.get("file_path") or given.get("path") or given.get("url") or ""
        return [(name, {_last(str(target))} if target else set())]
    typed = str(given.get("command") or "")
    command = re.sub(r"\"[^\"]*\s[^\"]*\"|'[^']*\s[^']*'|[\d&]?>+\s*[^\s;|&]+|\d>&\d", " ", typed)
    found = [(parts[0], {_last(w) for w in parts[1:]
                        if (not w.startswith("-") or w == "-m") and not re.match(r"[<&]|\d+$", w)})
            for parts in segments(command) if not only_looks(parts)]
    return [(program, its or {f"typed {zlib.crc32(typed.encode('utf-8', 'replace'))}"}) if program in INTERPRETERS else (program, its)
            for program, its in found]


def works_again(broken, now, every=False):
    """Is `now` the command that failed, or more of the same? Other tests that pass prove nothing.

    "pytest" after "pytest test_a.py" does; the other way round does not. Of a chain like
    "add && commit && push" the last one counts; with `every`, all of them: then the chain ended
    well and only its output held the error, so which part it came from is unknown.
    """
    return bool(broken) and all(any(program == name and its <= given for program, its in now)
                                for name, given in (broken if every else broken[-1:]))


def filters(name, given):
    """The parts of a command that let only some lines through, such as `| grep cart`."""
    typed = str(given.get("command") or "") if name in SHELLS and isinstance(given, dict) else ""
    return {part.strip() for part in re.findall(r"\|\s*((?:e?grep|rg|findstr|select-string)\b[^|;&\n]*)", typed, re.I)}


def result_text(block):
    inner = block.get("content")
    if isinstance(inner, list):
        inner = "\n".join(b.get("text", "") for b in inner if isinstance(b, dict) and b.get("type") == "text")
    return inner if isinstance(inner, str) else ""


def failed(name, given, block):
    """The error lines of a tool result, or [] when it went well."""
    text = result_text(block)
    if text.startswith(NOT_A_FAILURE):
        return []
    if block.get("is_error"):
        return error_lines(text)
    if name in SHELLS and keys(name, given) and SURELY.search(text):
        return error_lines("\n".join(line for line in text.splitlines() if SURELY.search(line)))
    return []


def records(path, start=0):
    """(offset, record) for every record with a message, from `start` on."""
    with open(path, "rb") as f:
        f.seek(start)
        offset = start
        for raw in f:
            here, offset = offset, offset + len(raw)
            if len(raw) > MAX_RECORD or b'"message"' not in raw:
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(record.get("message"), dict) and not record.get("isMeta"):
                yield here, record


def blocks(record):
    content = record["message"].get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def scan(path):
    """Every failure in one transcript: [offset of the call, its id, time, [checksums per error line]]."""
    calls, found = {}, []
    for offset, record in records(path):
        for block in blocks(record):
            if block.get("type") == "tool_use":
                calls[block.get("id")] = (offset, block.get("name"), block.get("input"))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                at, name, given = calls.pop(block["tool_use_id"])
                lines = failed(name, given, block)
                if lines:
                    found.append([at, block["tool_use_id"], record.get("timestamp") or "", [mark(w) for _, w in lines]])
    return found


# ---- the index ----

def transcripts(project_dir):
    yield from project_dir.glob("*.jsonl")
    yield from project_dir.glob("*/subagents/agent-*.jsonl")


def session_of(path):
    return path.parent.parent.name if path.parent.name == "subagents" else path.stem


def load_index(project_dir, cache_dir, skip_session=None, seconds=None):
    """{transcript: failures}, after reading the transcripts that changed.

    With `seconds`, stop reading after that long: the rest is read next time.
    """
    cache = cache_dir / f"{project_dir.name}.fixes.json"
    try:
        stored = json.loads(cache.read_text(encoding="utf-8"))
        old = stored["files"] if stored["version"] == INDEX_VERSION else {}
    except (OSError, ValueError, KeyError, TypeError):
        old = {}
    until = time.monotonic() + seconds if seconds is not None else None
    files, changed = {}, False
    for path in transcripts(project_dir):
        name = path.relative_to(project_dir).as_posix()
        known = old.get(name)
        if session_of(path) == skip_session:
            if known:
                files[name] = known
            continue
        try:
            stat = path.stat()
            if not known or known["mtime"] != stat.st_mtime or known["size"] != stat.st_size:
                if until is not None and time.monotonic() >= until:
                    continue
                known = {"mtime": stat.st_mtime, "size": stat.st_size, "failures": scan(path)}
                changed = True
        except OSError:
            continue
        files[name] = known
    if changed or len(files) < len(old):
        cache_dir.mkdir(parents=True, exist_ok=True)
        temporary = cache.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps({"version": INDEX_VERSION, "files": files}), encoding="utf-8")
        os.replace(temporary, cache)
    return {project_dir / name: entry["failures"] for name, entry in files.items() if session_of(Path(name)) != skip_session}


# ---- looking an error up ----

def query_lines(text):
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) == 1:  # typed by hand: take it as it is, also when it is one word
        only = words(lines[0])
        return [only] if only else []
    return [found for _, found in error_lines(text)]


def matches(index, wanted):
    """[(how alike, same?, path, failure, line)] for every failure like one of the wanted lines."""
    wanted = [set(mark(w)) for w in wanted]
    failures = [(path, failure) for path, all_of_it in index.items() for failure in all_of_it]
    seen_in = {}
    for _, failure in failures:
        for word in {w for line in failure[3] for w in line}:
            seen_in[word] = seen_in.get(word, 0) + 1

    def weight(these):  # a word in every error says little, a rare one a lot
        return sum(1 + math.log((1 + len(failures)) / seen_in.get(w, 1)) for w in these)

    found = []
    for path, failure in failures:
        best = (0, False, None)
        for line in failure[3]:
            for want in wanted:
                both = want & set(line)
                if not both:
                    continue
                same = both == want  # everything asked for is there
                alike = weight(both) / weight(want | set(line))
                best = max(best, (1 + alike if same else alike, same, line), key=lambda b: b[0])
        if best[0] >= ALIKE:
            found.append((best[0], best[1], path, failure, best[2]))
    return found


def minutes(start, end):
    try:
        one, two = (datetime.datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S") for t in (start, end))
    except ValueError:
        return None
    return max(0, round((two - one).total_seconds() / 60))


def story(path, failure, line=None, last_seen=-1):
    """What happened after this failure, up to the first time the same command worked for good.

    `last_seen` is where the same error stands for the last time in this transcript. A command
    that works before that place fixed nothing: the error came back.
    """
    at, call_id, when, marks = failure
    told = {"path": path, "session": session_of(path), "when": when, "command": None, "error": None, "steps": [],
            "tries": 0, "worked": None, "until": None, "why": None, "after": None}
    calls, mine, said, count, hidden, shown = {}, None, None, 0, False, set()
    for offset, record in records(path, at):
        if told["worked"]:
            # Only what Claude says right after it; a new question is another subject.
            if record.get("type") == "user" and not blocks(record):
                break
            spoken = [b["text"] for b in blocks(record) if b.get("type") == "text" and record.get("type") == "assistant"]
            if spoken:
                told["after"] = spoken[0].strip()
                break
            count += 1
            if count > MAX_CALLS + 20:
                break
            continue
        for block in blocks(record):
            kind = block.get("type")
            if kind == "text" and record.get("type") == "assistant" and block.get("text", "").strip():
                said = block["text"].strip()
            elif kind == "tool_use":
                calls[block.get("id")] = (block.get("name"), block.get("input") or {}, said)
                count += 1
            elif kind == "tool_result" and block.get("tool_use_id") in calls:
                name, given, before = calls.pop(block["tool_use_id"])
                errors = failed(name, given, block)
                if block["tool_use_id"] == call_id:
                    mine, hidden, shown = keys(name, given), not block.get("is_error"), filters(name, given)
                    told["command"] = describe(name, given)
                    told["error"] = next((text for text, w in errors if line is None or mark(w) == line), None)
                    continue
                if mine is None:
                    continue
                again = works_again(mine, keys(name, given), hidden)
                if again and (errors or block.get("is_error")):
                    told["tries"] += 1
                # A new filter may just hide the error
                elif again and offset > last_seen and filters(name, given) <= shown:
                    told["worked"], told["until"] = describe(name, given), record.get("timestamp") or ""
                    break
                elif not block.get("is_error") and not errors and changes(name, given):
                    told["steps"].append(describe(name, given))
                    told["why"] = before or told["why"]
        if count > MAX_CALLS:
            break
    return told


def changes(name, given):
    return name not in LOOKING and (name not in SHELLS or bool(keys(name, given)))


def describe(name, given):
    """(what was done, [removed, added])"""
    if name in SHELLS:
        return f"ran {given.get('command') or ''}", []
    file = given.get("file_path") or given.get("notebook_path")
    if name == "Edit":
        return f"edited {file}", [f"- {given.get('old_string') or ''}", f"+ {given.get('new_string') or ''}"]
    if name == "Write":
        return f"wrote {file}", []
    return f"used {name}" + (f" on {file}" if file else ""), []


def stories(found, limit):
    """The stories behind the matches, the best first. One error that kept coming back until it
    was fixed is one story, not one for every try."""
    told, done, last, seen = [], {}, {}, {}
    found = sorted(found, key=lambda f: (str(f[2]), f[3][0]))
    for match in found:
        last[(match[2], tuple(match[4]))] = match
        seen.setdefault(tuple(match[4]), {}).setdefault(session_of(match[2]), []).append(match[3][2])
    for score, same, path, failure, line in found:
        if failure[2] <= done.get(path, ""):
            continue
        final = last[(path, tuple(line))][3]
        one = story(path, failure, line, final[0])
        if not one["worked"] and final[0] != failure[0]:  # too far apart to follow: then from the last time it was seen
            one = story(path, final, line, final[0])
        one["same"] = same
        one["back"] = sum(1 for session, times in seen[tuple(line)].items()
                          if one["until"] and session != one["session"] and max(times) > one["until"])
        # Not fixed: later failures in this session are the same unfinished story.
        done[path] = one["until"] or "9999"
        told.append(one)
    told.sort(key=lambda s: s["when"], reverse=True)
    told.sort(key=lambda s: (not s["same"], not s["worked"]))
    return told[:limit] if limit else told


def most_often(index, limit):
    """[(sessions, times, matches)] for the errors that came back in the most sessions."""
    groups = {}
    for path, all_of_it in index.items():
        for failure in all_of_it:
            for line in failure[3]:
                groups.setdefault(tuple(line), []).append((2, True, path, failure, line))
    ranked = sorted(groups.values(), key=lambda g: (len({session_of(m[2]) for m in g}), len(g)), reverse=True)
    chosen, covered = [], set()
    for group in ranked:
        sessions = {session_of(m[2]) for m in group}
        these = {(m[2], m[3][0]) for m in group}
        if len(sessions) < 2 or len(chosen) == limit:
            break
        if len(these & covered) * 2 > len(these):  # another line of the same failures
            continue
        covered |= these
        chosen.append((len(sessions), len(group), group))
    return chosen
