---
name: token-audit
description: Analyze this session's token consumption — context size, cache efficiency, heaviest tool results, wasted re-reads — and suggest targeted savings.
disable-model-invocation: true
allowed-tools: Bash
---

# Token Audit

1. Run the analyzer against the current session:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/audit.py"
```

2. Show the script's report verbatim in a code block. Do not re-format or expand it.

3. Below the report, add **at most 3** recommendations, each tied to a concrete
   item in the report (a heavy tool result, a re-read file, a low cache-hit ratio).
   Examples of good recommendations:
   - "The 12k-token Bash result came from an unpiped test run — append `2>&1 | tail -40`."
   - "`src/big.ts` was read 4 times — Grep for the symbol and Read a slice instead."
   - "Context is at 150k — /compact at the next natural break."

Keep the whole response under 30 lines. The audit must not itself waste tokens.
