"""token-saver のガード判定ロジック（純関数）。

すべての判定関数は ((action, reason), new_state) を返す。
action は "allow" | "deny"。state は不変扱いで、更新時は新しい dict を返す。

設計原則:
- フックは LLM の外で動く。allow は 0 トークン、deny の reason だけが文脈に入る。
  だから reason は短く、必ず「次にどうすればいいか」を含める。
- ソフトガードは deny-once: 同一キーの 2 回目は必ず allow。
  モデルが本当に必要と判断したら同じ呼び出しを繰り返すだけでオーバーライドできる。
- 迷ったら allow（false positive はユーザー体験を壊す。fail-open）。
"""
from __future__ import annotations

import json
import os
import re
import tempfile

# ---------------------------------------------------------------- 定数

LOCKFILE_RE = re.compile(
    r"(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|Cargo\.lock|poetry\.lock"
    r"|uv\.lock|composer\.lock|Gemfile\.lock|go\.sum|flake\.lock)\b"
)
MINIFIED_RE = re.compile(r"\.(min\.(js|css)|map)\b")

# 出力が長くなりがちなコマンド（ソフトガード対象）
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
# 出力を絞る工夫が既にあるか
OUTPUT_LIMITED_RE = re.compile(
    r"(\|\s*(tail|head|wc|grep|rg|sed|awk)\b"
    r"|(?<![0-9])>(?!&)"          # ファイルへのリダイレクト（2>&1 は除外）
    r"|--quiet\b|--silent\b|(^|\s)-q\b|2>/dev/null)"
)
GREP_LIMITED_RE = re.compile(
    r"(\|\s*(head|tail|wc)\b|--files-with-matches|-l\b|-c\b|--count"
    r"|--include|-g\b|-t\b|-m\s*\d|--max-count)"
)
GIT_LOG_BOUNDED_RE = re.compile(r"(-n\b|\s-\d+\b|--max-count|--oneline|\S+\.\.)")
FIND_FILTERED_RE = re.compile(r"(-maxdepth|-name\b|-iname\b|-path\b|-mmin\b|-mtime\b|-newer\b)")

HARD_CAT_SIZE = 200_000     # bytes: これ以上のファイルの cat は拒否
HARD_READ_SIZE = 256_000    # bytes: これ以上の無制限 Read は拒否
SOFT_READ_LINES = 600       # 行: これ以上の無制限 Read は deny-once
SOFT_WRITE_SIZE = 8_000     # bytes: 既存ファイルへの Write は deny-once
NUDGE_THRESHOLDS = (100_000, 140_000, 170_000)

RETRY_HINT = "Retry the same call once to override."


# ---------------------------------------------------------------- state

def new_state() -> dict:
    return {"enabled": True, "denied_once": {}, "reads": {}, "nudged": []}


def runtime_base_dir() -> str:
    """state/ログの置き場。XDG_RUNTIME_DIR が使えない環境（WSL2/Windows 等）は OS の tempdir に退避。"""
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
    """保存できたら True。失敗は握りつぶす（呼び出し側がソフトガード無効化で対処）。"""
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
    """path -> (exists, size, mtime, line_count)。行数は 5MB までのみ数える。"""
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


# ---------------------------------------------------------------- ヘルパ

def _allow(state):
    return ("allow", None), state


def _deny(state, reason):
    return ("deny", reason), state


def _soft_deny(state, key, reason):
    """deny-once: 初回は deny、同一キーの 2 回目以降は allow。"""
    if key in state["denied_once"]:
        return _allow(state)
    ns = {**state, "denied_once": {**state["denied_once"], key: True}}
    return _deny(ns, f"{reason} {RETRY_HINT}")


def record_read(state: dict, path: str, mtime: float, full: bool) -> dict:
    reads = {**state["reads"], path: {"mtime": mtime, "full": full}}
    return {**state, "reads": reads}


def reset_context_memory(state: dict) -> dict:
    """compaction / clear 後: 文脈が消えたので再読ガードと nudge を解除する。"""
    return {**state, "reads": {}, "nudged": [], "denied_once": {}}


# ---------------------------------------------------------------- Bash

def check_bash(command: str, state: dict, stat_fn=default_stat):
    if not state.get("enabled", True):
        return _allow(state)
    cmd = command.strip()

    # --- ハードガード（常に拒否、代替手段を提示） ---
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

    # --- ソフトガード（deny-once） ---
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


# ---------------------------------------------------------------- 出力の切り詰め

TRUNC_TRIGGER = 8_000  # chars ≒ 2000 tokens を超えた Bash 出力は切り詰める
TRUNC_HEAD = 3_000
TRUNC_TAIL = 4_000     # ビルド/テストはエラーが末尾に出るので tail を厚めに


def truncate_output(text: str, log_path: str,
                    trigger: int = TRUNC_TRIGGER,
                    head: int = TRUNC_HEAD,
                    tail: int = TRUNC_TAIL):
    """長い出力を 先頭+案内+末尾 に圧縮する。全文は log_path に保存済みの前提。

    行の途中で切ると断片がノイズになるので、必ず行境界で切る。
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


# ---------------------------------------------------------------- コンテキスト圧

def context_tokens_from_lines(lines) -> int | None:
    """transcript JSONL の末尾行群から現在のコンテキストサイズを推定する。

    最後の assistant メッセージの usage が最も正確:
    input_tokens + cache_read + cache_creation ≒ 現在の文脈サイズ。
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
    """超えた閾値のうち未発火の最大のものを返し、それ以下は発火済みにする。"""
    fired = set(state.get("nudged", []))
    crossed = [t for t in NUDGE_THRESHOLDS if tokens >= t]
    if not crossed:
        return None, state
    top = max(crossed)
    if top in fired:
        return None, state
    ns = {**state, "nudged": sorted(fired | set(crossed))}
    return top, ns
