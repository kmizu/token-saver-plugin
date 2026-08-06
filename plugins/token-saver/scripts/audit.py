#!/usr/bin/env python3
"""Session token-consumption report CLI (invoked from the token-audit skill).

usage: audit.py [transcript.jsonl]
Without an argument, auto-detects the latest transcript in the Claude Code
project directory corresponding to the current cwd.
"""
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import auditlib  # noqa: E402


def find_transcript() -> str | None:
    munged = re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
    pattern = os.path.expanduser(f"~/.claude/projects/{munged}/*.jsonl")
    candidates = glob.glob(pattern)
    if not candidates:
        return None
    return max(candidates, key=os.path.getmtime)


def main(argv) -> int:
    path = argv[1] if len(argv) > 1 else find_transcript()
    if not path or not os.path.exists(path):
        print("audit: transcript not found; pass the .jsonl path explicitly")
        return 1
    with open(path, encoding="utf-8", errors="replace") as f:
        report = auditlib.render_report(auditlib.analyze(f))
    print(f"transcript: {path}")
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
