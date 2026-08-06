"""Guard decision logic for token-saver (pure functions).

Every decision function returns ((action, reason), new_state).
action is "allow" | "deny". state is treated as immutable; updates return a new dict.

Design principles:
- Hooks run outside the LLM. An allow costs 0 tokens; only a deny's reason enters
  the context. So keep reasons short and always include "what to do next".
- Soft guards are deny-once: the second occurrence of the same key is always
  allowed. If the model decides it really needs the call, it can override just
  by repeating the same call.
- When in doubt, allow (false positives ruin the user experience; fail-open).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile

# ---------------------------------------------------------------- constants

LOCKFILE_RE = re.compile(
    r"(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|Cargo\.lock|poetry\.lock"
    r"|uv\.lock|composer\.lock|Gemfile\.lock|go\.sum|flake\.lock)\b"
)
MINIFIED_RE = re.compile(r"\.(min\.(js|css)|map)\b")

# Commands whose output tends to get long (soft-guard targets)
VERBOSE_CMD_RE = re.compile(
    r"(^|[;&|]\s*)("
    r"(npm|pnpm|yarn|bun)\s+(install|ci|add|remove|update|test|build|run\s+\S+)"
    r"|cargo\s+(build|test|run|check|clippy)"
    r"|make\b"
    r"|(mvn|gradle|\./gradlew)\s"
    r"|pytest\b"
    r"|tox\b"
    r"|go\s+(build|test)\b"
    r"|tsc\b"
    r"|(webpack|vite\s+build|next\s+build)"
    r"|docker\s+(build|compose\s+up)"
    r"|(pip|pip3|uv\s+pip)\s+install"
    r")"
)
# Is some measure to limit the output already present?
OUTPUT_LIMITED_RE = re.compile(
    r"(\|\s*(tail|head|wc|grep|rg|sed|awk)\b"
    r"|(?<![0-9])>(?!&)"          # redirect to a file (excluding 2>&1)
    r"|--quiet\b|--silent\b|(^|\s)-q\b|2>/dev/null)"
)
GREP_LIMITED_RE = re.compile(
    r"(\|\s*(head|tail|wc)\b|--files-with-matches|-l\b|-c\b|--count"
    r"|--include|-g\b|-t\b|-m\s*\d|--max-count)"
)
GIT_LOG_BOUNDED_RE = re.compile(r"(-n\b|\s-\d+\b|--max-count|--oneline|\S+\.\.)")
FIND_FILTERED_RE = re.compile(r"(-maxdepth|-name\b|-iname\b|-path\b|-mmin\b|-mtime\b|-newer\b)")

HARD_CAT_SIZE = 200_000     # bytes: deny cat of files larger than this
HARD_READ_SIZE = 256_000    # bytes: deny unbounded Read of files larger than this
SOFT_READ_LINES = 600       # lines: unbounded Read beyond this is deny-once
SOFT_WRITE_SIZE = 8_000     # bytes: Write to an existing file is deny-once
NUDGE_THRESHOLDS = (100_000, 140_000, 170_000)

RETRY_HINT = "Retry the same call once to override."


# ---------------------------------------------------------------- state

def new_state() -> dict:
    return {"enabled": True, "denied_once": {}, "reads": {}, "edits": {},
            "nudged": [], "bash_out": {}, "bash_prev": {}, "saved_chars": 0}


def runtime_base_dir() -> str:
    """Where state/logs live. Environments without a usable XDG_RUNTIME_DIR (WSL2/Windows etc.) fall back to the OS tempdir."""
    root = os.environ.get("XDG_RUNTIME_DIR")
    if root and os.path.isdir(root) and os.access(root, os.W_OK):
        return os.path.join(root, "claude-token-saver")
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return os.path.join(tempfile.gettempdir(), f"claude-token-saver-{uid}")


def state_path(session_id: str, base_dir: str | None = None) -> str:
    base = base_dir or runtime_base_dir()
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", session_id or "unknown")
    return os.path.join(base, f"state-{safe}.json")


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        base = new_state()
        return {**base, **st}
    except (OSError, ValueError):
        return new_state()


def save_state(path: str, state: dict) -> bool:
    """True if saved. Failures are swallowed (the caller copes by disabling soft guards)."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def default_stat(path: str):
    """path -> (exists, size, mtime, line_count). Lines are counted only up to 5MB."""
    try:
        st = os.stat(path)
    except OSError:
        return (False, 0, 0.0, 0)
    lines = 0
    if st.st_size <= 5_000_000:
        try:
            with open(path, "rb") as f:
                lines = sum(1 for _ in f)
        except OSError:
            lines = 0
    return (True, st.st_size, st.st_mtime, lines)


# ---------------------------------------------------------------- helpers

def _allow(state):
    return ("allow", None), state


def _deny(state, reason):
    return ("deny", reason), state


def _soft_deny(state, key, reason):
    """deny-once: deny the first time, allow from the second occurrence of the same key on."""
    if key in state["denied_once"]:
        return _allow(state)
    ns = {**state, "denied_once": {**state["denied_once"], key: True}}
    return _deny(ns, f"{reason} {RETRY_HINT}")


def record_read(state: dict, path: str, mtime: float, full: bool) -> dict:
    reads = {**state["reads"], path: {"mtime": mtime, "full": full}}
    return {**state, "reads": reads}


def record_edit(state: dict, path: str, mtime: float) -> dict:
    """Remember the post-Edit mtime so an immediate full re-read can be nudged."""
    return {**state, "edits": {**state.get("edits", {}), path: mtime}}


def reset_context_memory(state: dict) -> dict:
    """After compaction / clear: the context is gone, so lift the re-read guards and nudges."""
    return {**state, "reads": {}, "edits": {}, "nudged": [], "denied_once": {}}


def add_saved(state: dict, chars: int) -> dict:
    """Accumulate characters kept out of the context by output rewriting."""
    return {**state, "saved_chars": state.get("saved_chars", 0) + max(0, chars)}


# ---------------------------------------------------------------- Bash

def check_bash(command: str, state: dict, stat_fn=default_stat, symbol_file_fn=None):
    if not state.get("enabled", True):
        return _allow(state)
    cmd = command.strip()

    # `codemap show` of a symbol whose file was just edited is the same waste as
    # re-Reading right after an Edit: the new body is already in the context.
    m = re.search(r"codemap(?:\.py)?\s+show\s+([A-Za-z_]\w*)", cmd)
    if m and symbol_file_fn:
        try:
            f = symbol_file_fn(m.group(1))
        except Exception:
            f = None
        if f and f in state.get("edits", {}):
            _, _, mtime, _ = stat_fn(f)
            if state["edits"][f] == mtime:   # unchanged since our Edit; else it's a real read
                return _soft_deny(
                    state, f"showedit:{m.group(1)}",
                    f"You just edited {os.path.basename(f)}; the new body is already in your context.")

    # --- hard guards (always deny, suggest an alternative) ---
    pager = re.search(r"(^|[;&|]\s*)(cat|bat|less|more)\s", cmd)
    if pager:
        if LOCKFILE_RE.search(cmd):
            return _deny(state, "Lockfile is huge; use jq/grep for the specific key instead.")
        if MINIFIED_RE.search(cmd) or "node_modules/" in cmd:
            return _deny(state, "Minified/vendored file; grep for the symbol you need instead.")
        m = re.match(r"^cat\s+(?:-\w+\s+)*([^\s;|&<>]+)\s*$", cmd)
        if m:
            exists, size, _, _ = stat_fn(m.group(1))
            if exists and size > HARD_CAT_SIZE:
                return _deny(state, f"File is {size // 1000}KB; Read a slice (offset/limit) or grep it.")

    if re.search(r"\btail\s+(-\w+\s+)*-f\b", cmd) or re.search(r"(^|[;&|]\s*)watch\s", cmd):
        return _deny(state, "Never-terminating command; run a bounded variant instead.")

    if re.search(r"(^|[;&|]\s*)find\s", cmd) and not FIND_FILTERED_RE.search(cmd):
        return _deny(state, "Unbounded find; add -maxdepth/-name, or use the Glob tool.")

    # --- soft guards (deny-once) ---
    if VERBOSE_CMD_RE.search(cmd) and not OUTPUT_LIMITED_RE.search(cmd):
        return _soft_deny(
            state, f"bash:{cmd}",
            "Verbose output expected; append `2>&1 | tail -40` (errors surface at the end).",
        )

    if re.search(r"git\s+log\b", cmd) and not GIT_LOG_BOUNDED_RE.search(cmd):
        return _soft_deny(state, f"bash:{cmd}", "Unbounded git log; use `git log --oneline -20`.")

    if re.search(r"(^|[;&|]\s*)(rg\s|grep\s+[^|]*-[a-zA-Z]*r)", cmd) and not GREP_LIMITED_RE.search(cmd):
        return _soft_deny(
            state, f"bash:{cmd}",
            "Broad recursive search; use the Grep tool with head_limit, or pipe to `| head -30`.",
        )

    return _allow(state)


# ---------------------------------------------------------------- Read

def check_read(tool_input: dict, state: dict, stat_fn=default_stat,
               codemap_cmd: str | None = None):
    if not state.get("enabled", True):
        return _allow(state)
    path = tool_input.get("file_path", "")
    bounded = "limit" in tool_input or "offset" in tool_input
    if bounded:
        return _allow(state)

    exists, size, mtime, lines = stat_fn(path)
    base = os.path.basename(path)

    if "node_modules/" in path or LOCKFILE_RE.search(base) or MINIFIED_RE.search(base):
        return _deny(state, "Vendored/generated file; grep or jq the specific part you need.")
    if exists and size > HARD_READ_SIZE:
        return _deny(
            state,
            f"File is {size // 1000}KB; check structure first (wc -l, grep), then Read a slice.",
        )

    prev = state["reads"].get(path)
    if prev and prev.get("full") and exists and prev.get("mtime") == mtime:
        return _soft_deny(
            state, f"reread:{path}:{mtime}",
            "File unchanged and already in context from an earlier Read.",
        )

    if exists and state.get("edits", {}).get(path) == mtime:
        return _soft_deny(
            state, f"reread-edit:{path}:{mtime}",
            "Edit already applied; trust it, or Read just a slice (offset/limit) around the change.",
        )

    if exists and lines > SOFT_READ_LINES:
        if codemap_cmd:
            hint = (f"{lines} lines; outline first: `{codemap_cmd} outline {path}`,"
                    f" then `show <symbol>` or Read slices.")
        else:
            hint = f"{lines} lines; Grep to locate, then Read with offset/limit."
        return _soft_deny(state, f"read:{path}", hint)

    return _allow(state)


# ---------------------------------------------------------------- Grep / Write

def check_grep(tool_input: dict, state: dict):
    if not state.get("enabled", True):
        return _allow(state)
    if tool_input.get("output_mode") == "content" and "head_limit" not in tool_input:
        key = f"grep:{tool_input.get('pattern', '')}"
        return _soft_deny(state, key, "Content mode without head_limit can flood; add head_limit (e.g. 30).")
    return _allow(state)


def check_write(tool_input: dict, state: dict, stat_fn=default_stat):
    if not state.get("enabled", True):
        return _allow(state)
    path = tool_input.get("file_path", "")
    exists, size, _, _ = stat_fn(path)
    if exists and size > SOFT_WRITE_SIZE:
        return _soft_deny(
            state, f"write:{path}",
            "Prefer Edit for existing files: Write re-emits the whole file (output tokens cost ~5x input).",
        )
    return _allow(state)


# ---------------------------------------------------------------- output hygiene

# CSI / OSC / two-byte escape sequences (colors, cursor moves, hyperlinks)
ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
# git's human-audience hint decoration ('(use "git add ..." to ...)'): deterministic
# boilerplate the model knows by heart — droppable noise in the same class as ANSI.
GIT_HINT_RE = re.compile(r'^\s*\(use "git [^"]+"[^)]*\.?\)\s*$')
REPEAT_MIN = 4          # collapse runs of at least this many identical lines
DEDUP_MIN_CHARS = 300   # dedup only pays off above this size
DEDUP_KEEP = 50         # commands remembered per session for dedup
CAP_GREP_LINES = 60
CAP_GLOB_LINES = 40
GREP_FULL_LINES = 6     # grep lines shown with match text; the rest become pointers

# Numbers that change between otherwise-identical runs: durations, hex addresses,
# clock times, and the digest in our own stash-log filenames (it hashes the raw
# output, so it shifts with the timings). Integers (counts!) are deliberately
# NOT normalized.
VOLATILE_RE = re.compile(
    r"(\d+\.\d+\s?m?s\b|0x[0-9a-fA-F]{4,}|\d{2}:\d{2}:\d{2}|[0-9a-f]{10}\.log\b)")
POINTER_RE = re.compile(r"([^\s:]+):(\d+)")


def clean_output(text: str):
    """(cleaned, removed_chars): strip ANSI escapes and collapse runs of identical
    non-blank lines. Lossless — nothing the model needs is removed."""
    cleaned = ANSI_RE.sub("", text)
    lines = [l for l in cleaned.split("\n") if not GIT_HINT_RE.match(l)]
    out: list = []
    i = 0
    while i < len(lines):
        j = i
        while j < len(lines) and lines[j] == lines[i]:
            j += 1
        run = j - i
        marker = f"… [token-saver] line above repeated {run}x"
        # Collapse only when the marker is actually shorter than what it replaces.
        if run >= REPEAT_MIN and lines[i].strip() and (run - 1) * (len(lines[i]) + 1) > len(marker):
            out.append(lines[i])
            out.append(marker)
        else:
            out.extend(lines[i:j])
        i = j
    collapsed = "\n".join(out)
    return collapsed, len(text) - len(collapsed)


def dedup_output(command: str, text: str, state: dict):
    """Byte-identical repeat of the same command's output -> one-line replacement.

    (replacement | None, new_state). Exact match only, so no information is lost:
    "nothing changed since the last run" is the entire message.
    """
    if len(text) < DEDUP_MIN_CHARS:
        return None, state
    cmd_key = hashlib.sha1(command.strip().encode("utf-8", "replace")).hexdigest()[:12]
    normalized = VOLATILE_RE.sub("~", text)
    out_key = hashlib.sha1(normalized.encode("utf-8", "replace")).hexdigest()[:12]
    seen = state.get("bash_out", {})
    if seen.get(cmd_key) == out_key:
        lines = text.count("\n") + 1
        return (f"[token-saver] identical to the previous run "
                f"({lines} lines, {len(text) // 1000}KB, timings normalized)."), state
    seen = {**seen, cmd_key: out_key}
    if len(seen) > DEDUP_KEEP:
        seen = dict(list(seen.items())[-DEDUP_KEEP:])
    return None, {**state, "bash_out": seen}


DELTA_KEEP = 8            # commands whose previous output is remembered for deltas
DELTA_MAX_STORE = 24_000  # chars: bigger outputs are not stored (state stays small)
DELTA_MAX_RATIO = 0.35    # more change than this is a rewrite, not an evolution


def delta_output(command: str, text: str, state: dict):
    """Same command re-run with a small drift -> emit only the changed lines.

    (replacement | None, new_state). Unchanged content is already in the context
    from the previous run (the same argument that justifies exact dedup), and every
    changed line is shown, so nothing unrecoverable is lost. Lines that differ only
    in volatile numbers (timings etc.) do not count as changes."""
    cmd_key = hashlib.sha1(command.strip().encode("utf-8", "replace")).hexdigest()[:12]
    prev = state.get("bash_prev", {}).get(cmd_key)
    ns = state
    if len(text) <= DELTA_MAX_STORE:
        store = {**state.get("bash_prev", {}), cmd_key: text}
        if len(store) > DELTA_KEEP:
            store = dict(list(store.items())[-DELTA_KEEP:])
        ns = {**state, "bash_prev": store}
    if prev is None or prev == text:
        return None, ns
    old = prev.split("\n")
    new = text.split("\n")
    old_n = [VOLATILE_RE.sub("~", l) for l in old]
    new_n = [VOLATILE_RE.sub("~", l) for l in new]
    import difflib
    sm = difflib.SequenceMatcher(a=old_n, b=new_n, autojunk=False)
    removed: list = []
    added: list = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("delete", "replace"):
            removed.extend(old[i1:i2])
        if tag in ("insert", "replace"):
            added.extend(new[j1:j2])
    if not removed and not added:
        return None, ns          # volatile-only drift; exact dedup handles messaging
    if (len(removed) + len(added)) > DELTA_MAX_RATIO * max(len(old), len(new)):
        return None, ns
    parts = [f"[token-saver] same command; only the drift vs the previous run "
             f"(+{len(added)} -{len(removed)} lines):"]
    parts += [f"- {l}" for l in removed]
    parts += [f"+ {l}" for l in added]
    repl = "\n".join(parts)
    if len(repl) >= len(text):
        return None, ns
    return repl, ns


def cap_lines(text: str, max_lines: int):
    """(capped, omitted_line_count): keep the first max_lines lines, count the rest."""
    lines = text.rstrip("\n").split("\n")
    if len(lines) <= max_lines:
        return text, 0
    omitted = len(lines) - max_lines
    capped = ("\n".join(lines[:max_lines])
              + f"\n… [token-saver] +{omitted} more lines omitted — narrow the query for the rest.")
    return capped, omitted


def _line_ranges(nums) -> str:
    """[10,11,12,15] -> "10-12,15" (lossless compression of pointer lists)."""
    out: list = []
    start = prev = None
    for n in [int(x) for x in nums]:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append(f"{start}-{prev}" if prev > start else f"{start}")
            start = prev = n
    if start is not None:
        out.append(f"{start}-{prev}" if prev > start else f"{start}")
    return ",".join(out)


def cap_grep(text: str, full_lines: int = GREP_FULL_LINES):
    """(capped, omitted): keep the first lines with match text; reduce the rest to
    file:line pointers grouped per file (consecutive lines become ranges).
    Locations are all preserved — only the redundant match text of the tail is dropped."""
    lines = text.rstrip("\n").split("\n")
    if len(lines) <= full_lines:
        return text, 0
    head, tail = lines[:full_lines], lines[full_lines:]
    groups: dict = {}
    for ln in tail:
        m = POINTER_RE.match(ln)
        if not m:
            return cap_lines(text, CAP_GREP_LINES)   # unknown format: plain cap
        groups.setdefault(m.group(1), []).append(m.group(2))
    parts = [f"{path}:{_line_ranges(nums)}" for path, nums in groups.items()]
    pointers = " ".join(parts)
    if len(pointers) > 2_000:
        kept, used = [], 0
        for p in parts:
            if used + len(p) > 2_000:
                break
            kept.append(p)
            used += len(p) + 1
        pointers = (" ".join(kept)
                    + f" … (+{len(parts) - len(kept)} more files — narrow the pattern)")
    capped = ("\n".join(head)
              + f"\n… [token-saver] +{len(tail)} more matches, pointers only: {pointers}")
    return capped, len(tail)


# ---------------------------------------------------------------- progress collapse

# Per-item progress lines of common runners: pytest -v passes, jest/vitest checks,
# go test RUN/PASS, cargo compile/test-ok lines — plus runner header noise
# (cachedir/plugins/platform). Failure lines never match, and the collapse only
# runs on successful commands anyway.
PROGRESS_LINE_RE = re.compile(
    r"^(\S+::\S+\s+(PASSED|XPASS|SKIPPED)\b"
    r"|\s*[✓√]\s"
    r"|=== RUN\s|--- PASS:\s"
    r"|\s*(Compiling|Checking|Fresh|Downloading|Downloaded)\s"
    r"|test\s+\S+\s+\.\.\.\s+ok$"
    r"|platform\s+\S+\s+--\s|cachedir:|rootdir:|plugins:|metadata:"
    r")"
)
PROGRESS_MIN = 5   # fewer matching lines than this are not worth a marker


def collapse_progress(text: str, log_path: str):
    """(collapsed, removed_line_count): on a successful run, fold per-item progress
    lines (PASSED lists, compile progress) into one marker. Headers, summaries and
    anything unrecognized stay; the full list lives on in log_path (the caller
    stashes it), so this is pointer-preserving, not lossy."""
    lines = text.split("\n")
    kept: list = []
    marker_at = None
    removed = 0
    for ln in lines:
        if PROGRESS_LINE_RE.match(ln):
            if marker_at is None:
                marker_at = len(kept)
                kept.append("")
            removed += 1
        else:
            kept.append(ln)
    if removed < PROGRESS_MIN:
        return text, 0
    kept[marker_at] = (f"… [token-saver] {removed} per-item progress lines omitted"
                       f" (run succeeded) — full list: {log_path}")
    out = "\n".join(kept)
    if len(out) >= len(text):
        return text, 0
    return out, removed


# ---------------------------------------------------------------- diff caps

DIFF_FULL_CHARS = 1_200      # verbatim budget before hunks degrade to pointers
DIFF_POINTER_CHARS = 600     # budget for the pointer list (the log has every hunk anyway)
DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")
DIFF_FILE_RE = re.compile(r"^diff --git a/\S+ b/(\S+)")


def looks_like_diff(text: str) -> bool:
    head = text[:2_000]
    return head.startswith(("diff --git", "--- ")) or ("\n+++ " in head and "\n@@ -" in head)


def cap_diff(text: str, log_path: str, full_chars: int = DIFF_FULL_CHARS):
    """(capped, omitted_hunks): keep leading hunks verbatim; the rest become
    file:@start pointers. Every hunk location survives — unlike blind head+tail
    truncation, which silently drops middle hunks. Full diff stays in log_path."""
    if len(text) <= full_chars:
        return text, 0
    lines = text.rstrip("\n").split("\n")
    out: list = []
    used = 0
    pointers: list = []          # (file, new-file start line) in order
    cur_file = "?"
    verbatim = True
    for ln in lines:
        mf = DIFF_FILE_RE.match(ln)
        if mf:
            cur_file = mf.group(1)
        mh = DIFF_HUNK_RE.match(ln)
        if verbatim and mh and used + len(ln) > full_chars:
            verbatim = False     # degrade at a hunk boundary so kept hunks stay whole
        elif verbatim and used > full_chars * 3:
            verbatim = False     # one giant hunk: cut mid-hunk rather than keep it all
            out.append("… [token-saver] rest of this hunk only in the full diff")
        if verbatim:
            out.append(ln)
            used += len(ln) + 1
        elif mh:
            pointers.append((cur_file, mh.group(1)))
    if verbatim:
        return text, 0           # nothing was degraded; leave the diff whole
    if not pointers:
        capped = "\n".join(out) + f"\n… [token-saver] diff truncated — full diff: {log_path}"
        return capped, 0
    grouped: dict = {}
    for f, s in pointers:
        grouped.setdefault(f, []).append(s)
    parts = [f"{f}:@" + ",@".join(ss) for f, ss in grouped.items()]
    plist = " ".join(parts)
    if len(plist) > DIFF_POINTER_CHARS:
        kept, n = [], 0
        for p in parts:
            if n + len(p) > DIFF_POINTER_CHARS:
                break
            kept.append(p)
            n += len(p) + 1
        plist = " ".join(kept) + f" … (+{len(parts) - len(kept)} more files)"
    capped = ("\n".join(out)
              + f"\n… [token-saver] +{len(pointers)} more hunks as pointers"
              f" (full diff: {log_path}): {plist}")
    return capped, len(pointers)


# ---------------------------------------------------------------- output truncation

TRUNC_TRIGGER = 8_000  # chars: error output beyond this gets truncated
TRUNC_HEAD = 3_000
TRUNC_TAIL = 4_000     # builds/tests emit errors at the end, so keep the tail thicker
# Successful output (PASSED lists, install logs) carries little the model acts on,
# so it is cut tighter. The full text is always stashed with a pointer either way.
TRUNC_TRIGGER_OK = 5_000
TRUNC_HEAD_OK = 1_000
TRUNC_TAIL_OK = 1_300


def truncate_output(text: str, log_path: str,
                    trigger: int = TRUNC_TRIGGER,
                    head: int = TRUNC_HEAD,
                    tail: int = TRUNC_TAIL):
    """Compress long output into head + notice + tail. Assumes the full text is already saved to log_path.

    Cutting mid-line would leave noisy fragments, so always cut on line boundaries.
    """
    if len(text) <= trigger:
        return text, False
    head_part = text[:head]
    nl = head_part.rfind("\n")
    if nl > 0:
        head_part = head_part[:nl]
    tail_part = text[-tail:]
    nl = tail_part.find("\n")
    if nl >= 0:
        tail_part = tail_part[nl + 1:]
    omitted = text.count("\n") - head_part.count("\n") - tail_part.count("\n")
    marker = (
        f"\n… [token-saver] {omitted} lines ({len(text) // 1000}KB) truncated —"
        f" full output: {log_path}\n"
    )
    return head_part + marker + tail_part, True


# ---------------------------------------------------------------- context pressure

def context_tokens_from_lines(lines) -> int | None:
    """Estimate the current context size from the tail lines of the transcript JSONL.

    The usage of the last assistant message is the most accurate:
    input_tokens + cache_read + cache_creation ≈ current context size.
    """
    for line in reversed(list(lines)):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        usage = (obj.get("message") or {}).get("usage")
        if usage and "input_tokens" in usage:
            return (
                usage.get("input_tokens", 0)
                + usage.get("cache_read_input_tokens", 0)
                + usage.get("cache_creation_input_tokens", 0)
            )
    return None


def pick_nudge(tokens: int, state: dict):
    """Return the largest crossed threshold not yet fired, and mark it and everything below as fired."""
    fired = set(state.get("nudged", []))
    crossed = [t for t in NUDGE_THRESHOLDS if tokens >= t]
    if not crossed:
        return None, state
    top = max(crossed)
    if top in fired:
        return None, state
    ns = {**state, "nudged": sorted(fired | set(crossed))}
    return top, ns
