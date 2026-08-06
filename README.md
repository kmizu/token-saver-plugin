# token-saver

A Claude Code plugin that minimizes token consumption with **deterministic, LLM-free machinery**:
guard hooks, output truncation, codegraph-style structure queries, context-pressure warnings,
and delegation to cheap subagents.

## Install

```bash
claude plugin marketplace add kmizu/token-saver-plugin
claude plugin install token-saver@token-saver-plugin
```

Or interactively: `/plugin marketplace add kmizu/token-saver-plugin` → `/plugin install`.
Update later with `claude plugin update token-saver@token-saver-plugin`.

**Requirements:** Python 3.10+ resolvable as `python3` on PATH. No third-party packages — hooks
must start fast, so everything is stdlib-only.

**Native Windows:** supported. Hooks run under Git Bash when Git for Windows is installed,
otherwise PowerShell. Make sure `python3` resolves (`where python3`) — the Microsoft Store
Python provides a `python3.exe` alias; for python.org installs, add an alias yourself.
(WSL needs nothing special.)

## Design

Token leaks in agentic sessions come from a handful of predictable places:

| Leak source | Countermeasure | Mechanism |
|---|---|---|
| Huge tool results (cat of lockfiles, full-file reads, unbounded grep) | Block upfront, suggest a cheaper alternative | PreToolUse hook (`guard.py`) |
| Long command output (build/test logs) | ANSI-strip + collapse repeated lines (lossless), then truncate **before** it reaches context; full text saved to a file | PostToolUse `updatedToolOutput` (`post_tool.py`) |
| Green test runs listing every PASSED test | On success only, per-item progress lines fold into one counted marker; the full list stays in the stashed log | PostToolUse progress collapse |
| Huge diffs (blind truncation loses middle hunks) | Leading hunks verbatim, every remaining hunk kept as a `file:@line` pointer + full diff stashed | PostToolUse `cap_diff` |
| Re-running a command whose output didn't change (pytest, git diff …) | Identical repeats become a one-line "nothing changed" (durations/addresses normalized; counts never are) | PostToolUse dedup |
| Grep/Glob result floods | First matches keep their text; the rest collapse to file:line pointers (ranges) | PostToolUse |
| `codemap show` of a symbol you just edited | "The new body is already in your context" nudge, deny-once | PreToolUse + codemap cache |
| Re-reading unchanged files | mtime tracking, deny-once | PreToolUse + PostToolUse |
| Re-reading a file right after editing it | "Edit already applied; Read a slice if you must" nudge, deny-once | PreToolUse + PostToolUse |
| Write re-emitting whole files (output tokens cost ~5x input) | Steer to Edit | PreToolUse hook |
| Exploration polluting the main context | Delegate to disposable cheap subagents | `scout` / `digest` agents (haiku) |
| The explore loop itself (read → grep → read again) | Replace with code-graph queries | `codemap.py` CLI + `/token-saver:code-map` skill |
| Unnoticed context growth | One-shot nudges when crossing 100k/140k/170k tokens | UserPromptSubmit hook (`context_probe.py`) |
| Model non-cooperation | Tiny behavioral creed (<200 tokens) injected once | SessionStart hook |

Principles:

- **Hooks run outside the LLM.** An allow costs 0 tokens; only deny reasons enter the context,
  so they are short and always include the next move.
- **Soft guards are deny-once.** If the model really needs the call, repeating it once goes
  through. No fights with the model.
- **Fail-open.** A harness bug must never break the session. Where state cannot be persisted,
  soft guards disable themselves to structurally rule out infinite deny loops.
- **Output rewriting is lossless or pointer-preserving.** ANSI/dup-collapsing removes nothing
  the model needs; dedup fires only on repeats identical up to timing noise (counts are never
  normalized); progress collapse runs on successful commands only and stashes the full list;
  diff caps keep every hunk location; truncation always links the stashed full text.
  Savings that cost correctness are not savings.
- **The harness itself is light.** Skills use `disable-model-invocation: true`, so the standing
  cost is just the creed plus two agent descriptions.

On a benchmarked bug-fix iteration against this repository (real command outputs, real file
sizes), each release has roughly **halved context bytes again**: vanilla ≈ 64k tokens,
v0.2 ≈ 23k, v0.3 ≈ 10k, v0.4 ≈ 5.2k, v0.6 ≈ 2.5k (~25x vs no plugin). Success-path output
is compressed aggressively (progress collapse, tighter truncation) while error output keeps
its generous limits, so diagnostic detail is kept exactly where it matters.

## Usage

| Command | What it does |
|---|---|
| `/token-saver:token-audit` | Token breakdown for this session (top 10 heaviest tool results, re-read files, cache efficiency) + suggestions |
| `/token-saver:token-diet` | Apply the frugal-context playbook |
| `/token-saver:token-diet off` / `on` / `status` | Disable / re-enable / inspect guards + the savings meter (tokens trimmed by hooks) |
| `/token-saver:code-map overview` | Whole-repo map: every file with its top symbols, one query |
| `/token-saver:code-map find <name>` | Where is this symbol defined — file:line, without reading files |
| `/token-saver:code-map outline <file>` | Symbol outline of a file (replaces a full-file read) |
| `/token-saver:code-map doc <symbol>` | Signature + docstring — the "what does X do" view |
| `/token-saver:code-map show <symbol>` | Just that symbol's source body (replaces an 80-line slice read) |
| `/token-saver:code-map callers <fn>` | Project-internal call sites = impact analysis (all indexed languages) |

Day to day you do nothing: guards and truncation fire automatically. Truncated outputs show
the path of the full log, which can be grepped when needed.

## Code map (codegraph exploration)

An stdlib-only take on the idea that replacing full-file reads with **code-graph queries** cuts
exploration tokens roughly 10x ([reference article, JA](https://zenn.dev/nocodesolutions/articles/19f0d415af42be)).
No external indexer, no MCP server — zero dependencies, zero standing tokens.

- **Nodes** = symbols. Python via `ast` (accurate), JS/TS/Rust/Go/Java/Scala/Kotlin/Ruby via
  lightweight regexes.
- **Edges** = calls, in every indexed language (Python via `ast`, the rest via a
  name-before-paren scan). **Noise removal** is the key to precision per the article:
  builtins/syntax keywords are dropped at extraction time, calls to anything not defined in
  the project at query time.
- The index refreshes incrementally by mtime on every query; the cache lives in the runtime
  dir and never touches your working tree.
- Guard denials for oversized reads point to `codemap outline` as the next move, and the
  SessionStart creed injects the CLI path, so the model uses it unprompted.

## Development

```bash
pytest tests/ -q                                # all tests
claude plugin validate ./plugins/token-saver    # plugin manifest
claude plugin validate .                        # marketplace manifest
```

All guard decisions are pure functions in `plugins/token-saver/scripts/tslib.py`
(`codemaplib.py` for the code map). To add or change a rule, write the test first in
`tests/`. Entry-layer scripts are thin stdin→stdout shims; invariants are documented
in `CLAUDE.md`.
