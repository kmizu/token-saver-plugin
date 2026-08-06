# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Repository of **token-saver**, a plugin that cuts Claude Code token consumption. The repository
itself is a marketplace (`.claude-plugin/marketplace.json`); the plugin lives in
`plugins/token-saver/`.

## Commands

```bash
pytest tests/ -q                                # run all tests
pytest tests/test_tslib.py -q -k reread         # single test
claude plugin validate ./plugins/token-saver    # validate plugin
claude plugin validate .                        # validate marketplace
```

Dependencies are Python stdlib only (to keep hook startup cost minimal; adding dependencies
is not allowed).

## Architecture

Control is split into two layers:

1. **Pure logic layer** — `plugins/token-saver/scripts/tslib.py` / `auditlib.py` /
   `codemaplib.py` (code map = lightweight code graph: symbol extraction, mtime-incremental
   index, queries). All side-effect-free functions; guard decisions return
   `((action, reason), new_state)`.
   **Add or change rules only here, and always write the test in `tests/` first.**
2. **Entry layer** — `guard.py` (PreToolUse) / `post_tool.py` (PostToolUse) /
   `context_probe.py` (UserPromptSubmit) / `session_start.py` (SessionStart) /
   `guardctl.py`, `audit.py`, `codemap.py` (CLIs launched from skills/Bash).
   Thin shims that read stdin JSON, call tslib, and print hook JSON to stdout.

Hooks are registered in `hooks/hooks.json`. Skills live in `skills/*/SKILL.md`, agents in
`agents/*.md`.

## Invariants (breaking these causes incidents — required reading)

- **fail-open**: the entry layer swallows exceptions and falls back to allow. A guard bug
  must never break the user's session.
- **deny-once**: soft guards record into `state["denied_once"]`; the second occurrence of the
  same key must allow. Breaking this creates an infinite deny loop (the soft-guard abandonment
  on save failure in `guard.py` exists for the same reason — do not remove it).
- **Deny reasons: short, with the next move**: reason strings enter the model's context
  verbatim = they cost tokens.
- **State location**: `tslib.runtime_base_dir()`. XDG_RUNTIME_DIR can be missing on WSL2
  (a bug we actually hit), so the fallback is `tempfile.gettempdir()`. Never hardcode /tmp —
  native Windows has no /tmp.
- **Skills use `disable-model-invocation: true`** to keep standing token cost at zero. Do not
  remove it.
- SessionStart resets state on `source=clear/compact`. After compaction the context is gone;
  keeping the re-read guard would block legitimate Reads.
- **codemap stores calls raw**; project-internal filtering (noise removal) happens at query
  time in `project_edges()`. Filtering at save time would go stale against definition changes
  in other files under mtime-incremental updates. The cache lives under the runtime dir
  (never pollute the repository). Bump `MAP_VERSION` whenever the stored shape or extraction
  output changes — stale caches are reused via mtime and would silently keep the old shape.
- **Output rewriting must be lossless or pointer-preserving**: dedup fires only when a
  command's output is identical up to volatile numbers (durations, hex addresses, clock
  times, our own stash-log digests — integer counts are deliberately never normalized);
  repeated-line collapse only when the marker is shorter than what it replaces; grep caps
  keep every location as file:line pointers; diff caps keep every hunk as a `file:@line`
  pointer; progress collapse fires **only on successful commands** (`isError` false) and
  must stash the full text first; truncation must keep the full-log path. A rewrite that
  loses unrecoverable information is a performance bug, not a saving.

## Testing

TDD is assumed. A behavior-changing PR goes: tslib test → implementation → `pytest -q` GREEN →
`claude plugin validate`. Integration-check hooks with fake stdin
(see git log or the README development section for examples; `echo '{...}' | python3 guard.py`).
