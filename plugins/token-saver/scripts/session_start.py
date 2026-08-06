#!/usr/bin/env python3
"""SessionStart: 節約の行動規範を極小コスト（150トークン弱）で注入する。

フックは「強制」を担い、この注入は「協力」を引き出す。両輪で効く。
clear/compact 後は文脈が消えているので、再読ガード等の記憶もリセットする。
"""
import os
import sys

_CODEMAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codemap.py")

CREED = f"""[token-saver] Frugal-context rules (hooks enforce these; deny reasons show the fix):
- Structure questions (where is X defined / who calls X / file outline): run
  `python3 {_CODEMAP} find|callers|outline <arg>` — file:line pointers instead of reading files.
- Locate before reading: Grep/Glob or codemap first, then Read slices (offset/limit) of big files.
- Never re-read unchanged files. Never cat lockfiles/minified/vendored code.
- Long commands: append `2>&1 | tail -40`. Oversized outputs are auto-truncated; full log path is shown in the result.
- Broad exploration / big-file digestion -> delegate to token-saver:scout / token-saver:digest subagents; keep raw dumps out of this context.
- Modify with Edit, not Write: Write re-emits the whole file (output tokens ~5x input price).
- Keep replies lean; never echo file contents back.
- /token-saver:token-audit = where tokens went. /token-saver:token-diet on|off|status = guard control."""


def main() -> None:
    from common import read_hook_input, globally_disabled, emit
    import tslib

    data = read_hook_input()
    source = data.get("source", "startup")
    sp = tslib.state_path(data.get("session_id", ""))

    if source == "clear":
        tslib.save_state(sp, tslib.new_state())
    elif source == "compact":
        tslib.save_state(sp, tslib.reset_context_memory(tslib.load_state(sp)))

    if globally_disabled():
        return
    if source in ("startup", "clear", "compact"):
        emit({
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": CREED,
            }
        })


if __name__ == "__main__":
    try:
        main()
    except Exception:  # fail-open
        sys.exit(0)
