#!/usr/bin/env python3
"""PostToolUse: rewrite tool output before it reaches the context, record Read/Edit history.

Bash: ANSI strip + repeated-line collapse (lossless), byte-identical repeat dedup,
then head+tail truncation of anything still long (full text stashed under logs/).
Grep/Glob: cap flooding result lists at a fixed number of lines.
Every character removed is added to the session's savings counter.
"""
import hashlib
import os
import sys


def output_text(data):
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

    if tool == "Edit":
        path = resolve(tool_input.get("file_path", ""), data.get("cwd") or ".")
        exists, _, mtime, _ = tslib.default_stat(path)
        if exists:
            sp = tslib.state_path(session)
            tslib.save_state(sp, tslib.record_edit(tslib.load_state(sp), path, mtime))
        return

    if tool not in ("Bash", "Grep", "Glob"):
        return
    text, rebuild = output_text(data)
    if text is None:
        return
    sp = tslib.state_path(session)
    state = tslib.load_state(sp)

    if tool == "Bash":
        raw = data.get("tool_output") or data.get("tool_response")
        # Unknown shape counts as an error: keep the generous limits when in doubt.
        is_err = raw.get("isError", True) if isinstance(raw, dict) else True
        trigger, head, tail = (
            (tslib.TRUNC_TRIGGER, tslib.TRUNC_HEAD, tslib.TRUNC_TAIL) if is_err
            else (tslib.TRUNC_TRIGGER_OK, tslib.TRUNC_HEAD_OK, tslib.TRUNC_TAIL_OK))
        digest = hashlib.sha1(text[:4096].encode("utf-8", "replace")).hexdigest()[:10]
        log_path = os.path.join(LOG_DIR, f"{session[:8] or 'sess'}-{digest}.log")
        stashed = False

        def stash():
            nonlocal stashed
            if not stashed:
                os.makedirs(LOG_DIR, exist_ok=True)
                with open(log_path, "w", encoding="utf-8", errors="replace") as f:
                    f.write(text)
                stashed = True

        final, _ = tslib.clean_output(text)
        if not is_err:
            collapsed, n = tslib.collapse_progress(final, log_path)
            if n:
                stash()          # every folded line stays recoverable
                final = collapsed
        command = tool_input.get("command", "")
        replacement, state = tslib.dedup_output(command, final, state)
        drift = None
        if replacement is None:
            drift, state = tslib.delta_output(command, final, state)
        if replacement is not None:
            final = replacement
        elif drift is not None:
            stash()              # unchanged bulk is recoverable from the log
            final = drift
        elif len(final) > trigger:
            stash()
            if not is_err and tslib.looks_like_diff(final):
                capped, _ = tslib.cap_diff(final, log_path)
                final = capped if capped != final else tslib.truncate_output(
                    final, log_path, trigger=trigger, head=head, tail=tail)[0]
            else:
                final, _ = tslib.truncate_output(final, log_path, trigger=trigger, head=head, tail=tail)
    elif tool == "Grep":
        final, _ = tslib.cap_grep(text)
    else:
        final, _ = tslib.cap_lines(text, tslib.CAP_GLOB_LINES)

    if final == text:
        tslib.save_state(sp, state)  # keep the dedup hash record even when unmodified
        return
    tslib.save_state(sp, tslib.add_saved(state, len(text) - len(final)))
    emit({
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "updatedToolOutput": rebuild(final),
        }
    })


if __name__ == "__main__":
    try:
        main()
    except Exception:  # fail-open
        sys.exit(0)
