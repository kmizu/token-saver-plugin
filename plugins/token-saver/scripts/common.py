"""Shared logic for hook entry points. Policy: fail-open no matter what (never break the session)."""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tslib

BASE_DIR = tslib.runtime_base_dir()
DISABLED_FLAG = os.path.join(BASE_DIR, "disabled")
LOG_DIR = os.path.join(BASE_DIR, "logs")


def read_hook_input() -> dict:
    try:
        return json.load(sys.stdin)
    except (ValueError, OSError):
        return {}


def globally_disabled() -> bool:
    return os.path.exists(DISABLED_FLAG)


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def resolve(path: str, cwd: str) -> str:
    return path if os.path.isabs(path) else os.path.join(cwd or ".", path)
