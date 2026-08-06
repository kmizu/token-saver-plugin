#!/usr/bin/env python3
"""PostToolUse: (1) truncate long Bash output before it reaches the context (2) record Read history.

Swapping the output via updatedToolOutput keeps the trimmed tokens entirely out
of the context. The full text is saved under logs/ and the notice line shows the
path (grep it there when needed).
"""
import hashlib
import os
import sys


def bash_output_text(data):
    """Absorb the shape variance of tool_output (str / {content: str}) and extract the body."""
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
