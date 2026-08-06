---
name: token-diet
description: Control token-saver guards (on/off/status) or load the full frugal-context playbook.
disable-model-invocation: true
argument-hint: "[on|off|status]"
allowed-tools: Bash
---

# Token Diet

Arguments given: `$ARGUMENTS`

## If the argument is `on`, `off`, or `status`

Run and report the output in one line:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/guardctl.py" $ARGUMENTS
```

`off` disables all guards/truncation (all sessions) — for when the user needs raw
full outputs. Remind them to re-enable with `/token-saver:token-diet on`.

## If no argument: apply the frugal-context playbook

Follow these for the rest of the session:

1. **Locate, then read.** Grep/Glob to find the spot; Read with offset/limit.
   Full-file reads only for files you will edit heavily right now.
2. **Delegate sweeps.** Multi-file exploration goes to the `token-saver:scout`
   agent; single big file/log/diff digestion goes to `token-saver:digest`.
   Their context is discarded — only the short digest returns.
3. **Bound every command.** `2>&1 | tail -40` on builds/tests; `--oneline -20`
   on git log; never bare `find`/`grep -r`. Full logs are auto-saved; grep the
   saved log file instead of re-running verbosely.
4. **Edit, don't rewrite.** Output tokens cost ~5x input. Write only for new files.
5. **Never re-read unchanged files.** It's already in context.
6. **Answer lean.** No echoing file contents, no restating unchanged plans.
7. **Watch pressure.** On [token-saver] context warnings: wrap up, then /compact
   at a natural break; start heavy new work in a fresh context when possible.
