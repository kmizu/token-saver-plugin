#!/usr/bin/env python3
"""UserPromptSubmit: コンテキスト圧を監視し、閾値を跨いだ時だけ一度警告する。

トランスクリプト末尾の assistant usage（input + cache_read + cache_creation）が
現在の文脈サイズの正確な値。ファイルは末尾 64KB だけ読むので高速。
発火は各閾値につき 1 回（compact 後はリセットされ再武装する）。
"""
import os
import sys

TAIL_BYTES = 65536


def tail_lines(path: str):
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - TAIL_BYTES))
        return f.read().decode("utf-8", "replace").splitlines()


def main() -> None:
    from common import read_hook_input, globally_disabled, emit
    import tslib

    data = read_hook_input()
    if not data or globally_disabled():
        return
    tp = data.get("transcript_path", "")
    if not tp or not os.path.exists(tp):
        return
    tokens = tslib.context_tokens_from_lines(tail_lines(tp))
    if tokens is None:
        return
    sp = tslib.state_path(data.get("session_id", ""))
    state = tslib.load_state(sp)
    threshold, state = tslib.pick_nudge(tokens, state)
    tslib.save_state(sp, state)
    if threshold is not None:
        emit({
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": (
                    f"[token-saver] Context ~{tokens // 1000}k tokens (crossed "
                    f"{threshold // 1000}k). Wrap up open threads, prefer /compact at the "
                    "next natural break, avoid new full-file reads, delegate sweeps to scout."
                ),
            }
        })


if __name__ == "__main__":
    try:
        main()
    except Exception:  # fail-open
        sys.exit(0)
