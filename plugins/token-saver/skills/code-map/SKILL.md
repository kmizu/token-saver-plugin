---
name: code-map
description: Query the repo's code structure (symbols, outlines, callers) instead of reading files — codegraph-style token saving.
disable-model-invocation: true
argument-hint: "[build|stats|overview|outline <file>|find <name>|doc <name>|show <name>|callers <name>]"
allowed-tools: Bash
---

# Code Map

Arguments given: `$ARGUMENTS`

A lightweight code graph of the current repo (symbols = nodes, project-internal
calls = edges, external/builtin calls removed as noise). Querying it costs a few
lines; reading files costs thousands of tokens. The index auto-refreshes by
mtime on every query — `build` is never required first.

## If arguments are given

Run and show the output verbatim (do not re-explain it):

```bash
"${CLAUDE_PLUGIN_ROOT}/bin/token-saver" codemap $ARGUMENTS
```

If the output is pointers (`file:line`), Read only a small slice around a
pointer when the actual code is needed — never the whole file.

## If no argument: adopt the structure-first workflow

For the rest of the session, before reading any file, ask whether a query answers it:

| Question | Query |
|---|---|
| What's in this repo? (start here) | `codemap overview` |
| Where is `X` defined? | `codemap find X` |
| What's in this file? | `codemap outline <path>` |
| What does `X` do? (signature + docstring) | `codemap doc X` |
| I'm about to change `X` (full body) | `codemap show X` |
| Who calls `X`? (impact analysis) | `codemap callers X` |
| How big is this repo's surface? | `codemap stats` |

Then `codemap stats` once and report one line: files/symbols/edges indexed.

Notes: call edges cover all indexed languages (Python precisely via ast, others via a
lightweight scan). The index lives outside the repo (runtime dir) and never touches the
working tree.
