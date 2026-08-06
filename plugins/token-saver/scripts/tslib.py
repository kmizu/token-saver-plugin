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
    return {"enabled": True, "denied_once": {}, "reads": {}, "nudged": []}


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


def reset_context_memory(state: dict) -> dict:
    """After compaction / clear: the context is gone, so lift the re-read guards and nudges."""
    return {**state, "reads": {}, "nudged": [], "denied_once": {}}


# ---------------------------------------------------------------- Bash

def check_bash(command: str, state: dict, stat_fn=default_stat):
    if not state.get("enabled", True):
        return _allow(state)
    cmd = command.strip()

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

    if exists and lines > SOFT_READ_LINES:
        if codemap_cmd:
            hint = f"{lines} lines; outline first: `{codemap_cmd} outline {path}`, then Read slices."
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


# ---------------------------------------------------------------- output truncation

TRUNC_TRIGGER = 8_000  # chars: Bash output beyond this (≈ 2000 tokens) gets truncated
TRUNC_HEAD = 3_000
TRUNC_TAIL = 4_000     # builds/tests emit errors at the end, so keep the tail thicker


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
