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
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/codemap.py" $ARGUMENTS
```

If the output is pointers (`file:line`), Read only a small slice around a
pointer when the actual code is needed — never the whole file.

## If no argument: adopt the structure-first workflow

For the rest of the session, before reading any file, ask whether a query answers it:

| Question | Query |
|---|---|
| What's in this repo? (start here) | `codemap.py overview` |
| Where is `X` defined? | `codemap.py find X` |
| What's in this file? | `codemap.py outline <path>` |
| What does `X` do? (signature + docstring) | `codemap.py doc X` |
| I'm about to change `X` (full body) | `codemap.py show X` |
| Who calls `X`? (impact analysis) | `codemap.py callers X` |
| How big is this repo's surface? | `codemap.py stats` |

Then `codemap.py stats` once and report one line: files/symbols/edges indexed.

Notes: call edges cover all indexed languages (Python precisely via ast, others via a
lightweight scan). The index lives outside the repo (runtime dir) and never touches the
working tree.
