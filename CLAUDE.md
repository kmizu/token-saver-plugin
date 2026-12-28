# CLAUDE.md

This repository is a plugin marketplace. Its one plugin, **token-saver**, lives in
`plugins/token-saver/` and is a Claude Code [mod](https://code.claude.com/docs/en/plugins/mods/overview):
plain JavaScript that Claude Code loads itself.

## Commands

```bash
claude plugin test plugins/token-saver        # unit tests
claude plugin validate plugins/token-saver    # also validate `.` for the marketplace
python3 bench/replay.py --steps 150           # cost with and without the plugin; spends no tokens
```

`claude plugin test` refuses to run where hooks modules are off, as inside some cloud sessions.

## Layout

- `hooks/clean.js`: pure text functions. Change output rules here, test first.
- `hooks/register.js`: the hooks. Everything that touches Claude Code goes through `$`.
- `bench/replay.py`: scripted session against a local stand-in for the API.

## Rules

- **Installing must be enough.** Claude Code copies only `plugins/token-saver/` on install. Up to
  0.7.0 the launcher looked for the Rust crate outside that directory, found nothing and exited 0,
  so an installed plugin did nothing and said nothing. No build step, runtime, `userConfig` prompt
  or file outside the plugin directory. Check a change through `claude plugin marketplace add` and
  `install`, not only `--plugin-dir`.
- **Measure the bill, not the bytes.** Run the benchmark before and after a change that claims to
  save. Removing text that is already cached makes requests dearer.
- **Never rewrite earlier messages.** Tool results may only change as they are first recorded.
- **Failed commands pass through untouched.** On success, either lose nothing or say in place what
  was left out and where the full text is.
- **The person's own settings win** over every default here, and each part has a
  `TOKEN_SAVER_DISABLE` name.
- **Some events are closed to us.** On Team and Enterprise logins Claude Code skips a person's mod
  on `prompt.section`, `prompt.context`, `session.compact` and `classic.*`. Don't build on them.
- Don't claim quality is unchanged from the benchmark: it can't show that.
