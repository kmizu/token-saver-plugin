#!/usr/bin/env python3
"""PreToolUse ガード: 無駄トークンの発生源になるツール呼び出しを事前に止める。

allow はトークンコスト 0。deny の reason だけが文脈に入る（短く、代替案つき）。
ソフトガードは deny-once なので、モデルは同じ呼び出しを繰り返すだけで通せる。
"""
import os
import sys

# 巨大ファイル Read の deny 理由に載せる「次の一手」。自分の隣の codemap.py を指す。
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

    if tool == "Bash":
        (action, reason), state = tslib.check_bash(
            tool_input.get("command", ""), state, stat_fn=stat_fn)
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
        # state が保存できない環境で deny-once を出すと毎回 deny の無限摩擦になる。
        # ソフトガードは諦め、ハードガードだけ生かす。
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
    except Exception:  # fail-open: ガードの不具合でセッションを壊さない
        sys.exit(0)
