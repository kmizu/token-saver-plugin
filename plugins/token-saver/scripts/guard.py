#!/usr/bin/env python3
"""PreToolUse guard: stop tool calls that would become sources of wasted tokens.

An allow costs 0 tokens. Only a deny's reason enters the context (short, with an
alternative). Soft guards are deny-once, so the model can get through just by
repeating the same call.
"""
import os
import sys

# The "next move" shown in deny reasons for huge-file Reads. Points at the codemap.py next to this file.
CODEMAP_CMD = f"python3 {os.path.join(os.path.dirname(os.path.abspath(__file__)), 'codemap.py')}"


def main() -> None:
    from common import read_hook_input, globally_disabled, emit, resolve
    import tslib

    data = read_hook_input()
    if not data or globally_disabled():
        return
    tool = data.get("tool_name", "")
    tool_input = data.get("tool_input") or {}
    cwd = data.get("cwd") or "."

    def stat_fn(path):
        return tslib.default_stat(resolve(path, cwd))

    sp = tslib.state_path(data.get("session_id", ""))
    state = tslib.load_state(sp)

    def symbol_file_fn(name):
        """Resolve a symbol to its file via the codemap cache. Load only — never
        build here: guards must stay instant. No cache -> None -> allow."""
        import codemaplib as cml
        cmap = cml.load_map(cml.cache_path(os.path.abspath(cwd)))
        if not cmap:
            return None
        for rel in sorted(cmap["files"]):
            for s in cmap["files"][rel]["symbols"]:
                if s[cml.NAME] == name:
                    return os.path.join(cmap["root"], rel)
        return None

    if tool == "Bash":
        (action, reason), state = tslib.check_bash(
            tool_input.get("command", ""), state, stat_fn=stat_fn,
            symbol_file_fn=symbol_file_fn)
    elif tool == "Read":
        (action, reason), state = tslib.check_read(
            tool_input, state, stat_fn=stat_fn, codemap_cmd=CODEMAP_CMD)
    elif tool == "Grep":
        (action, reason), state = tslib.check_grep(tool_input, state)
    elif tool == "Write":
        (action, reason), state = tslib.check_write(tool_input, state, stat_fn=stat_fn)
    else:
        return

    saved = tslib.save_state(sp, state)
    if not saved and reason and reason.endswith(tslib.RETRY_HINT):
        # Emitting deny-once in an environment where state cannot be saved would
        # mean denying every single time — endless friction. Give up on soft
        # guards and keep only the hard guards alive.
        return
    if action == "deny":
        emit({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"[token-saver] {reason}",
            }
        })


if __name__ == "__main__":
    try:
        main()
    except Exception:  # fail-open: a guard bug must not break the session
        sys.exit(0)
