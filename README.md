# token-saver

A Claude Code plugin that minimizes token consumption with **deterministic, LLM-free machinery**:
guard hooks, output rewriting, codegraph-style structure queries, context-pressure warnings,
and delegation to cheap subagents. Written in Rust — hooks run on every tool call, so startup
cost is the budget that matters.

## Install

```bash
claude plugin marketplace add kmizu/token-saver-plugin
claude plugin install token-saver@token-saver-plugin
```

Or interactively: `/plugin marketplace add kmizu/token-saver-plugin` → `/plugin install`.
Update later with `claude plugin update token-saver@token-saver-plugin`.

**Requirements:** a Rust toolchain (`cargo` on PATH — [rustup.rs](https://rustup.rs)). The first
hook invocation builds the binary once (a few seconds, zero third-party crates — std only);
every call after that is the built binary. No Python, no Node, no runtime dependencies.

**Native Windows:** supported. Hooks run under Git Bash when Git for Windows is installed,
otherwise PowerShell. (WSL needs nothing special.)

## Design

Token leaks in agentic sessions come from a handful of predictable places:

| Leak source | Countermeasure | Mechanism |
|---|---|---|
| Huge tool results (cat of lockfiles, full-file reads, unbounded grep) | Block upfront, suggest a cheaper alternative | PreToolUse (`guard`) |
| Long command output (build/test logs) | ANSI-strip, drop git hint boilerplate, collapse repeated lines, then truncate **before** it reaches context; full text saved to a file | PostToolUse `updatedToolOutput` (`post-tool`) |
| Green test runs listing every PASSED test | Per-item progress lines fold into one counted marker; the full list stays in the stashed log | PostToolUse progress collapse |
| Failing test runs re-printing the source around each failure | Source-echo lines and the repeated short-summary section fold; `>` expressions, `E` lines, pointers, captured output and tallies all survive | PostToolUse traceback folding |
| Re-running a command whose output didn't change (pytest, git diff …) | Identical repeats become a one-line "nothing changed" (durations/addresses normalized; counts never are) | PostToolUse dedup |
| Re-running a command whose output barely changed | Only the drifted lines enter context; removals are anchored by their first line, never re-printed | PostToolUse delta |
| Huge diffs (blind truncation loses middle hunks) | Leading hunks verbatim, every remaining hunk kept as a `file:@line` pointer + full diff stashed | PostToolUse `cap_diff` |
| Grep/Glob result floods | First matches keep their text; the rest collapse to file:line pointers (ranges) | PostToolUse |
| Re-reading unchanged files | mtime tracking, deny-once | PreToolUse + PostToolUse |
| Re-reading a file right after editing it | "Edit already applied; Read a slice if you must" nudge, deny-once | PreToolUse + PostToolUse |
| `codemap show` of a symbol you just edited | "The new body is already in your context" nudge, deny-once | PreToolUse + codemap cache |
| Write re-emitting whole files (output tokens cost ~5x input) | Steer to Edit | PreToolUse |
| Exploration polluting the main context | Delegate to disposable cheap subagents | `scout` / `digest` agents (haiku) |
| The explore loop itself (read → grep → read again) | Replace with code-graph queries | `token-saver codemap` + `/token-saver:code-map` skill |
| Unnoticed context growth | One-shot nudges when crossing 100k/140k/170k tokens | UserPromptSubmit (`context-probe`) |
| Model non-cooperation | Tiny behavioral creed (<200 tokens) injected once | SessionStart |

Principles:

- **Hooks run outside the LLM.** An allow costs 0 tokens; only deny reasons enter the context,
  so they are short and always include the next move.
- **Soft guards are deny-once.** If the model really needs the call, repeating it once goes
  through. No fights with the model.
- **Fail-open, at every layer.** A harness bug must never break the session: the binary
  swallows panics and exits 0, and the hook *registration* itself is guarded by a
  `test -x … || true` so that even a missing binary degrades to "allow, unchanged".
- **Output rewriting is lossless or pointer-preserving.** De-noising removes nothing the model
  needs; dedup fires only on repeats identical up to timing noise (counts are never
  normalized); progress collapse and diff caps stash the full text first; diff caps keep every
  hunk location; truncation always links the stashed full text. Savings that cost correctness
  are not savings.
- **The harness itself is light.** Skills use `disable-model-invocation: true`, so the standing
  cost is just the creed plus two agent descriptions.

On a benchmarked multi-iteration bug-fix loop against this repository (real command outputs,
real file sizes, a real failing→passing sequence), each release has roughly **halved context
bytes again**: vanilla ≈ 54k tokens, v0.2 ≈ 23k, v0.3 ≈ 10k, v0.4 ≈ 5.2k, v0.6 ≈ 3.2k,
v0.7 ≈ 1.6k (~17x less than no plugin on that loop). Success-path output is compressed
aggressively while error output keeps its diagnostic detail, so savings never cost debugging.

Hook latency, 50 invocations, same machine: **Python implementation 37.8 ms/call → Rust
2.3 ms/call** (1.6 ms when hooks point straight at the built binary).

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

Day to day you do nothing: guards and rewriting fire automatically. Compressed outputs always
show the path of the full log, which can be grepped when needed.

The same binary is usable directly:

```bash
token-saver codemap overview          # or outline/find/doc/show/callers/stats
token-saver guardctl status           # savings meter
token-saver audit [transcript.jsonl]  # session token breakdown
```

## Code map (codegraph exploration)

A dependency-free take on the idea that replacing full-file reads with **code-graph queries**
cuts exploration tokens roughly 10x
([reference article, JA](https://zenn.dev/nocodesolutions/articles/19f0d415af42be)).
No external indexer, no MCP server, no standing tokens.

- **Nodes** = symbols. Python (indentation-aware: kinds, parents, exact spans),
  JS/TS/Rust/Go/Java/Scala/Kotlin/Ruby via lightweight per-line scanners.
- **Edges** = calls, in every indexed language. **Noise removal** is the key to precision per
  the article: syntax keywords and builtins are dropped at extraction time, calls to anything
  not defined in the project at query time.
- Resolution is graded so you only pay for what you need: `overview` (whole repo) → `outline`
  (one file) → `doc` (what a symbol does) → `show` (the body you are about to change).
- The index refreshes incrementally by mtime on every query; the cache lives in the runtime
  dir and never touches your working tree.

## Development

```bash
cd rust
cargo test              # unit + integration tests (the binary is driven over real stdin)
cargo build --release
claude plugin validate ../plugins/token-saver
claude plugin validate ..
```

Pure logic lives in `rust/src/{rewrite,guard,codemap,audit}.rs`; `rust/src/main.rs` is a thin
stdin→stdout entry layer, one subcommand per hook event. To change a rule, write the test
first. Invariants are documented in `CLAUDE.md`.
