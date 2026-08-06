#!/usr/bin/env python3
"""Control CLI for the token-saver guards (invoked from the token-diet skill).

usage: guardctl.py on|off|status
off uses a flag file (shared by all sessions). The hooks check it on every run.
"""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import BASE_DIR, DISABLED_FLAG, LOG_DIR  # noqa: E402


def main(argv) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "off":
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(DISABLED_FLAG, "w", encoding="utf-8") as f:
            f.write("disabled by user\n")
        print("token-saver: guards DISABLED (all sessions). Re-enable: guardctl.py on")
    elif cmd == "on":
        try:
            os.remove(DISABLED_FLAG)
        except FileNotFoundError:
            pass
        print("token-saver: guards ENABLED")
    elif cmd == "status":
        enabled = not os.path.exists(DISABLED_FLAG)
        print(f"guards: {'ENABLED' if enabled else 'DISABLED'}")
        saved = 0
        for p in glob.glob(os.path.join(BASE_DIR, "state-*.json")):
            try:
                with open(p, encoding="utf-8") as f:
                    saved += json.load(f).get("saved_chars", 0)
            except (OSError, ValueError):
                pass
        if saved:
            print(f"hook savings: ~{saved // 4} tokens of tool output trimmed ({saved // 1000}KB)")
        if os.path.isdir(LOG_DIR):
            logs = sorted(os.listdir(LOG_DIR))
            total = sum(os.path.getsize(os.path.join(LOG_DIR, x)) for x in logs)
            print(f"saved full logs: {len(logs)} files, {total // 1000}KB in {LOG_DIR}")
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
