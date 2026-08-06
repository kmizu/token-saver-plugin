#!/usr/bin/env python3
"""PostToolUse: (1) 長い Bash 出力を文脈到達前に切り詰める (2) Read 履歴を記録する。

updatedToolOutput で出力を差し替えると、削った分のトークンは文脈に一切入らない。
全文は logs/ 配下に保存し、案内行でパスを知らせる（必要なら grep で掘れる）。
"""
import hashlib
import os
import sys


def bash_output_text(data):
    """tool_output の形の揺れ（str / {content: str}）を吸収して本文を取り出す。"""
    out = data.get("tool_output")
    if out is None:
        out = data.get("tool_response")
    if isinstance(out, str):
        return out, lambda new: new
    if isinstance(out, dict) and isinstance(out.get("content"), str):
        return out["content"], lambda new: {**out, "content": new}
    return None, None


def main() -> None:
    from common import read_hook_input, globally_disabled, emit, resolve, LOG_DIR
    import tslib

    data = read_hook_input()
    if not data or globally_disabled():
        return
    tool = data.get("tool_name", "")
    tool_input = data.get("tool_input") or {}
    session = data.get("session_id", "")

    if tool == "Read":
        path = resolve(tool_input.get("file_path", ""), data.get("cwd") or ".")
        exists, _, mtime, _ = tslib.default_stat(path)
        if exists:
            sp = tslib.state_path(session)
            state = tslib.load_state(sp)
            full = "offset" not in tool_input and "limit" not in tool_input
            tslib.save_state(sp, tslib.record_read(state, path, mtime=mtime, full=full))
        return

    if tool == "Bash":
        text, rebuild = bash_output_text(data)
        if text is None or len(text) <= tslib.TRUNC_TRIGGER:
            return
        digest = hashlib.sha1(text[:4096].encode("utf-8", "replace")).hexdigest()[:10]
        log_path = os.path.join(LOG_DIR, f"{session[:8] or 'sess'}-{digest}.log")
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(log_path, "w", encoding="utf-8", errors="replace") as f:
            f.write(text)
        new_text, truncated = tslib.truncate_output(text, log_path)
        if truncated:
            emit({
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "updatedToolOutput": rebuild(new_text),
                }
            })


if __name__ == "__main__":
    try:
        main()
    except Exception:  # fail-open
        sys.exit(0)
