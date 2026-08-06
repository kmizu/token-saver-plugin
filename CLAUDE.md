# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Repository of **token-saver**, a plugin that cuts Claude Code token consumption. The repository
itself is a marketplace (`.claude-plugin/marketplace.json`); the plugin lives in
`plugins/token-saver/`, and its implementation is the Rust crate in `rust/`.

## Commands

```bash
cd rust && cargo test                            # all tests (unit + hook integration)
cd rust && cargo test --lib rewrite              # one module
cd rust && cargo build --release                 # the binary the hooks run
claude plugin validate ./plugins/token-saver     # validate plugin
claude plugin validate .                         # validate marketplace
```

The crate has **zero third-party dependencies** (std only) — hooks run on every tool call, so
startup cost is the budget that matters. Adding a dependency is not allowed; JSON parsing and
all pattern scanning are hand-written for that reason.

## Architecture

Control is split into two layers:

1. **Pure logic layer** — `rust/src/rewrite.rs` (output rewriting), `guard.rs` (PreToolUse
   decisions), `codemap.rs` (lightweight code graph: symbol extraction, mtime-incremental
   index, queries), `audit.rs` (transcript analysis). Side-effect-free functions; guard
   decisions return `Decision::{Allow, Deny(reason)}` and mutate a passed-in `State`.
   **Add or change rules only here, and always write the test first.**
2. **Entry layer** — `rust/src/main.rs`, one subcommand per hook event
   (`guard` / `post-tool` / `session-start` / `context-probe`) plus the CLIs
   (`codemap` / `guardctl` / `audit`). Thin shims: read stdin JSON, call the logic layer,
   print hook JSON to stdout.

`plugins/token-saver/bin/token-saver` is a POSIX sh launcher: it execs the built binary, or
builds it once with cargo if absent. Hooks are registered in `hooks/hooks.json`, skills live in
`skills/*/SKILL.md`, agents in `agents/*.md`.

## Invariants (breaking these causes incidents — required reading)

- **fail-open at every layer**: the entry layer swallows panics and always exits 0; the shim
  exits 0 when cargo is missing; and `hooks.json` wraps every command in
  `test -x … || true`. That last one exists because a hook pointing at a *missing*
  implementation is a hard error that blocks every tool call — we deadlocked a live session
  that way during the Rust migration. A guard bug must never break the user's session.
- **deny-once**: soft guards record into `state.denied_once`; the second occurrence of the
  same key must allow. Breaking this creates an infinite deny loop (the soft-guard abandonment
  on save failure in `main.rs` exists for the same reason — do not remove it).
- **Deny reasons: short, with the next move**: reason strings enter the model's context
  verbatim = they cost tokens.
- **State location**: `state::runtime_base_dir()`. XDG_RUNTIME_DIR can be missing on WSL2
  (a bug we actually hit), so the fallback is the OS temp dir. Never hardcode /tmp —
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
  delta output shows every added line and anchors removals by their first line (the removed
  text was the previous run's output, already in context); repeated-line collapse only when
  the marker is shorter than what it replaces; grep caps keep every location as file:line
  pointers; diff caps keep every hunk as a `file:@line` pointer; progress collapse stashes the
  full text first and, on failing commands, folds only provably-non-diagnostic lines;
  traceback folding never touches `>` expressions, `E` lines, pointers, captured output or
  tallies; truncation must keep the full-log path. A rewrite that loses unrecoverable
  information is a performance bug, not a saving.

## Testing

TDD is assumed. A behavior-changing PR goes: test in the relevant `mod tests` (or
`rust/tests/hooks.rs` for entry-layer behavior) → implementation → `cargo test` GREEN →
`claude plugin validate`. The integration tests drive the real binary over real stdin, so they
also cover the hook JSON contract and the fail-open exit code.
