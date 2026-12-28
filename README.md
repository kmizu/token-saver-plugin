# token-saver

A Claude Code plugin that cuts token use once it is installed. There is nothing to build, configure
or remember to run.

```bash
claude plugin marketplace add kmizu/token-saver-plugin
claude plugin install token-saver@token-saver-plugin
```

Start a new session, then run `/token-saver` to see what it is doing. It needs Claude Code 2.1.304
or later and nothing else: no Rust, Node or Python.

## What it does

| Part | What changes | What you give up |
|---|---|---|
| `compact` | Long sessions are summarized near 167k tokens instead of 367k, so each later request re-reads less history | Details that a summary drops, sooner than before |
| `explore` | The built-in Explore subagent, which only searches code, runs on Sonnet when your session runs on Opus or Fable. By default it runs on Opus | Opus-level judgement inside those searches |
| `tools` | The definitions of Workflow, ScheduleWakeup, ReportFindings and ListAgents load when Claude asks for them. That is about 15,000 characters off every request | One extra step the first time one is used |
| `suggestions` | Claude Code stops asking the model to guess your next prompt, a request that re-reads the conversation | The grey suggestion in the prompt box |
| `output` | Successful commands lose colour codes, progress redraws, repeated lines and long lists of passing tests. API and MCP JSON loses its indentation | Nothing: folded test lists are saved in full and Claude gets the path |
| `guidance` | About 130 tokens asking Claude to batch tool calls and not to over-build, and never to save on validation, error handling, security or checking its work | |

Failed commands are never altered, because any line may be the diagnosis.

Your own choices win. If you have set an auto-compact window, a subagent model or a prompt
suggestion variable, token-saver leaves it alone. (`--autocompact` is the exception: a plugin can't
see that flag. Use `/autocompact` instead.) Behind Bedrock, Vertex, Foundry or a gateway, `explore`
stays off, because the `sonnet` alias may not resolve there.

To turn parts off, list them in an environment variable:

```bash
export TOKEN_SAVER_DISABLE=compact,explore
```

## How much it saves

`bench/replay.py` replays one scripted session through the real Claude Code, with and without the
plugin. A local server stands in for the model and prices each request, so a run costs nothing.

| Session (Opus 5.6, list prices) | Plain | With token-saver | Change |
|---|---|---|---|
| 40 steps, 1 code search | $1.73 | $1.43 | −17% |
| 150 steps, 4 code searches | $9.42 | $6.65 | −29% |
| 300 steps, 7 code searches | $19.18 | $13.50 | −30% |
| 40 steps, with `explore` off | $1.73 | $1.62 | −6% |
| 150 steps, with `explore` off | $9.42 | $7.37 | −22% |

What these numbers are not:

- **They are not a quality measurement.** The script fixes what the model does, so they can't show
  whether earlier compaction, Sonnet searches or the guidance change how well Claude works.
- **They leave out two parts.** The effect of `guidance` depends on a real model, and `suggestions`
  only applies to interactive sessions.
- **They depend on the script's assumptions**: about 2,000 tokens of tool output and 400 of model
  output per step, a one-hour cache, and a 12-step code search every 40 steps.

Short sessions with no code searches save little.

## Why these parts

Most token savers compress command output. Independent tests found that this rarely lowers the bill:

- [Kontext](https://kontext.security/blog/token-saving-tools-benchmark) compared five tools over
  hundreds of runs. The only reliable cost changes on coding tasks were increases.
- [JetBrains](https://blog.jetbrains.com/ai/2026/07/rtk-claude-code-token-savings/) measured +7.6%
  for rtk at low effort and no change at high effort.
- [vibecoding.cz](https://www.vibecoding.cz/en/add-ons-that-promise-cheaper-claude-code-measured-on-84-runs/)
  found add-ons that load up to 14,500 tokens at session start and never earn them back.

Claude Code already caps large outputs. What remains is history re-read on every request, the model
that subagents run on, and fixed text in each request, so token-saver works on those. The guidance
follows the one approach that lowered cost in
[JetBrains' test of Ponytail](https://blog.jetbrains.com/ai/2026/07/ponytail-skill-claude-tested/)
(median −10%). [Another test](https://www.stet.sh/blog/gpt-56-token-saving-modes) saw robustness
drop with that tool, which is why ours names what must not be cut.

## Development

```bash
claude plugin test plugins/token-saver       # unit tests
claude plugin validate plugins/token-saver
python3 bench/replay.py --steps 150          # about 30 seconds, no tokens spent
```
