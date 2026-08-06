//! Guard decisions (PreToolUse). Pure functions over `State`.
//!
//! An allow costs 0 tokens; only a deny's reason enters the context, so reasons
//! stay short and always carry the next move. Soft guards are deny-once: the
//! second occurrence of the same key always allows, so the model can override by
//! simply repeating the call.

use crate::state::State;

pub const HARD_CAT_SIZE: u64 = 200_000;
pub const HARD_READ_SIZE: u64 = 256_000;
pub const SOFT_READ_LINES: usize = 600;
pub const SOFT_WRITE_SIZE: u64 = 8_000;
pub const NUDGE_THRESHOLDS: [i64; 3] = [100_000, 140_000, 170_000];
pub const RETRY_HINT: &str = "Retry the same call once to override.";

#[derive(Debug, PartialEq)]
pub enum Decision {
    Allow,
    Deny(String),
}

impl Decision {
    pub fn is_deny(&self) -> bool {
        matches!(self, Decision::Deny(_))
    }
    pub fn reason(&self) -> Option<&str> {
        match self {
            Decision::Deny(r) => Some(r),
            Decision::Allow => None,
        }
    }
}

fn soft_deny(state: &mut State, key: &str, reason: &str) -> Decision {
    if state.denied_once.contains_key(key) {
        return Decision::Allow;
    }
    state.denied_once.insert(key.to_string(), true);
    Decision::Deny(format!("{} {}", reason, RETRY_HINT))
}

/// File stat callback: (exists, size, mtime, lines)
pub type StatFn<'a> = &'a dyn Fn(&str) -> (bool, u64, f64, usize);
/// Symbol -> defining file, resolved from the codemap cache (load only).
pub type SymbolFn<'a> = &'a dyn Fn(&str) -> Option<String>;

const LOCKFILES: [&str; 10] = [
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "poetry.lock",
    "uv.lock",
    "composer.lock",
    "Gemfile.lock",
    "go.sum",
    "flake.lock",
];

fn has_lockfile(s: &str) -> bool {
    LOCKFILES.iter().any(|l| s.contains(l))
}

fn is_minified(s: &str) -> bool {
    s.contains(".min.js") || s.contains(".min.css") || s.contains(".map")
}

/// Does a command segment start here (start of string, or after ; & |)?
fn segment_starts_with(cmd: &str, word: &str) -> bool {
    let mut prev_sep = true;
    let bytes: Vec<char> = cmd.chars().collect();
    let mut i = 0;
    while i < bytes.len() {
        let c = bytes[i];
        if c == ';' || c == '&' || c == '|' {
            prev_sep = true;
            i += 1;
            continue;
        }
        if c.is_whitespace() {
            i += 1;
            continue;
        }
        if prev_sep {
            let rest: String = bytes[i..].iter().collect();
            if rest.starts_with(word) {
                let after = bytes.get(i + word.chars().count());
                if matches!(after, Some(c) if c.is_whitespace()) || after.is_none() {
                    return true;
                }
            }
            prev_sep = false;
        }
        i += 1;
    }
    false
}

fn any_segment(cmd: &str, words: &[&str]) -> bool {
    words.iter().any(|w| segment_starts_with(cmd, w))
}

const VERBOSE_CMDS: [&str; 0] = [];

fn is_verbose_cmd(cmd: &str) -> bool {
    let _ = VERBOSE_CMDS;
    for pm in ["npm", "pnpm", "yarn", "bun"] {
        for sub in ["install", "ci", "add", "remove", "update", "test", "build", "run "] {
            if cmd.contains(&format!("{} {}", pm, sub)) {
                return true;
            }
        }
    }
    for sub in ["build", "test", "run", "check", "clippy"] {
        if cmd.contains(&format!("cargo {}", sub)) {
            return true;
        }
    }
    if segment_starts_with(cmd, "make") || cmd.contains("| make ") {
        return true;
    }
    for tool in ["mvn ", "gradle ", "./gradlew ", "pytest", "tox", "tsc", "webpack", "vite build", "next build"] {
        if cmd.contains(tool) {
            return true;
        }
    }
    for sub in ["go build", "go test", "docker build", "docker compose up"] {
        if cmd.contains(sub) {
            return true;
        }
    }
    for pip in ["pip install", "pip3 install", "uv pip install"] {
        if cmd.contains(pip) {
            return true;
        }
    }
    false
}

fn output_limited(cmd: &str) -> bool {
    for pipe in ["| tail", "|tail", "| head", "|head", "| wc", "|wc", "| grep", "|grep", "| rg", "|rg", "| sed", "|sed", "| awk", "|awk"] {
        if cmd.contains(pipe) {
            return true;
        }
    }
    if cmd.contains("--quiet") || cmd.contains("--silent") || cmd.contains("2>/dev/null") {
        return true;
    }
    if cmd.split_whitespace().any(|w| w == "-q") {
        return true;
    }
    // redirect to a file, excluding 2>&1
    let chars: Vec<char> = cmd.chars().collect();
    for (i, c) in chars.iter().enumerate() {
        if *c == '>' {
            let prev = if i > 0 { chars[i - 1] } else { ' ' };
            let next = chars.get(i + 1).copied().unwrap_or(' ');
            if !prev.is_ascii_digit() && next != '&' {
                return true;
            }
        }
    }
    false
}

fn grep_limited(cmd: &str) -> bool {
    for m in ["| head", "|head", "| tail", "|tail", "| wc", "|wc", "--files-with-matches", "--count", "--include", "--max-count"] {
        if cmd.contains(m) {
            return true;
        }
    }
    for w in cmd.split_whitespace() {
        if w == "-l" || w == "-c" || w == "-g" || w == "-t" || w.starts_with("-m") {
            return true;
        }
    }
    false
}

fn git_log_bounded(cmd: &str) -> bool {
    if cmd.contains("--max-count") || cmd.contains("--oneline") || cmd.contains("..") {
        return true;
    }
    for w in cmd.split_whitespace() {
        if w == "-n" || (w.starts_with('-') && w.len() > 1 && w[1..].chars().all(|c| c.is_ascii_digit())) {
            return true;
        }
    }
    false
}

fn find_filtered(cmd: &str) -> bool {
    ["-maxdepth", "-name", "-iname", "-path", "-mmin", "-mtime", "-newer"]
        .iter()
        .any(|f| cmd.contains(f))
}

/// `codemap ... show <name>` -> the symbol name
fn codemap_show_target(cmd: &str) -> Option<&str> {
    let at = cmd.find("codemap")?;
    let rest = &cmd[at..];
    let show = rest.find(" show ")?;
    let after = rest[show + 6..].trim_start();
    let end = after
        .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
        .unwrap_or(after.len());
    (end > 0).then(|| &after[..end])
}

pub fn check_bash(
    command: &str,
    state: &mut State,
    stat: StatFn,
    symbol_file: Option<SymbolFn>,
) -> Decision {
    if !state.enabled {
        return Decision::Allow;
    }
    let cmd = command.trim();

    // `codemap show` of a symbol whose file was just edited is the same waste as
    // re-Reading right after an Edit: the new body is already in the context.
    if let (Some(name), Some(resolve)) = (codemap_show_target(cmd), symbol_file) {
        if let Some(file) = resolve(name) {
            if let Some(recorded) = state.edits.get(&file).copied() {
                let (_, _, mtime, _) = stat(&file);
                if recorded == mtime {
                    let base = file.rsplit('/').next().unwrap_or(&file).to_string();
                    return soft_deny(
                        state,
                        &format!("showedit:{}", name),
                        &format!(
                            "You just edited {}; the new body is already in your context.",
                            base
                        ),
                    );
                }
            }
        }
    }

    // --- hard guards ---
    if any_segment(cmd, &["cat", "bat", "less", "more"]) {
        if has_lockfile(cmd) {
            return Decision::Deny(
                "Lockfile is huge; use jq/grep for the specific key instead.".into(),
            );
        }
        if is_minified(cmd) || cmd.contains("node_modules/") {
            return Decision::Deny(
                "Minified/vendored file; grep for the symbol you need instead.".into(),
            );
        }
        if let Some(path) = plain_cat_target(cmd) {
            let (exists, size, _, _) = stat(&path);
            if exists && size > HARD_CAT_SIZE {
                return Decision::Deny(format!(
                    "File is {}KB; Read a slice (offset/limit) or grep it.",
                    size / 1000
                ));
            }
        }
    }

    if cmd.contains("tail -f") || cmd.contains("tail -F") || segment_starts_with(cmd, "watch") {
        return Decision::Deny("Never-terminating command; run a bounded variant instead.".into());
    }

    if segment_starts_with(cmd, "find") && !find_filtered(cmd) {
        return Decision::Deny("Unbounded find; add -maxdepth/-name, or use the Glob tool.".into());
    }

    // --- soft guards (deny-once) ---
    if is_verbose_cmd(cmd) && !output_limited(cmd) {
        return soft_deny(
            state,
            &format!("bash:{}", cmd),
            "Verbose output expected; append `2>&1 | tail -40` (errors surface at the end).",
        );
    }
    if cmd.contains("git log") && !git_log_bounded(cmd) {
        return soft_deny(
            state,
            &format!("bash:{}", cmd),
            "Unbounded git log; use `git log --oneline -20`.",
        );
    }
    if (segment_starts_with(cmd, "rg") || recursive_grep(cmd)) && !grep_limited(cmd) {
        return soft_deny(
            state,
            &format!("bash:{}", cmd),
            "Broad recursive search; use the Grep tool with head_limit, or pipe to `| head -30`.",
        );
    }
    Decision::Allow
}

fn recursive_grep(cmd: &str) -> bool {
    if !segment_starts_with(cmd, "grep") {
        return false;
    }
    cmd.split_whitespace()
        .any(|w| w.starts_with('-') && !w.starts_with("--") && w.contains('r'))
}

fn plain_cat_target(cmd: &str) -> Option<String> {
    let rest = cmd.strip_prefix("cat ")?;
    if rest.contains(['|', ';', '&', '<', '>']) {
        return None;
    }
    let mut target = None;
    for w in rest.split_whitespace() {
        if w.starts_with('-') {
            continue;
        }
        if target.is_some() {
            return None; // more than one operand: not the simple shape
        }
        target = Some(w.to_string());
    }
    target
}

pub struct ReadInput<'a> {
    pub path: &'a str,
    pub bounded: bool,
}

pub fn check_read(
    input: &ReadInput,
    state: &mut State,
    stat: StatFn,
    codemap_cmd: Option<&str>,
) -> Decision {
    if !state.enabled {
        return Decision::Allow;
    }
    if input.bounded {
        return Decision::Allow;
    }
    let path = input.path;
    let (exists, size, mtime, lines) = stat(path);
    let base = path.rsplit('/').next().unwrap_or(path);

    if path.contains("node_modules/") || has_lockfile(base) || is_minified(base) {
        return Decision::Deny(
            "Vendored/generated file; grep or jq the specific part you need.".into(),
        );
    }
    if exists && size > HARD_READ_SIZE {
        return Decision::Deny(format!(
            "File is {}KB; check structure first (wc -l, grep), then Read a slice.",
            size / 1000
        ));
    }
    if let Some((prev_mtime, full)) = state.reads.get(path).copied() {
        if full && exists && prev_mtime == mtime {
            return soft_deny(
                state,
                &format!("reread:{}:{}", path, mtime),
                "File unchanged and already in context from an earlier Read.",
            );
        }
    }
    if exists && state.edits.get(path).copied() == Some(mtime) {
        return soft_deny(
            state,
            &format!("reread-edit:{}:{}", path, mtime),
            "Edit already applied; trust it, or Read just a slice (offset/limit) around the change.",
        );
    }
    if exists && lines > SOFT_READ_LINES {
        let hint = match codemap_cmd {
            Some(cm) => format!(
                "{} lines; outline first: `{} outline {}`, then `show <symbol>` or Read slices.",
                lines, cm, path
            ),
            None => format!("{} lines; Grep to locate, then Read with offset/limit.", lines),
        };
        return soft_deny(state, &format!("read:{}", path), &hint);
    }
    Decision::Allow
}

pub fn check_grep(pattern: &str, output_mode: Option<&str>, has_head_limit: bool, state: &mut State) -> Decision {
    if !state.enabled {
        return Decision::Allow;
    }
    if output_mode == Some("content") && !has_head_limit {
        return soft_deny(
            state,
            &format!("grep:{}", pattern),
            "Content mode without head_limit can flood; add head_limit (e.g. 30).",
        );
    }
    Decision::Allow
}

pub fn check_write(path: &str, state: &mut State, stat: StatFn) -> Decision {
    if !state.enabled {
        return Decision::Allow;
    }
    let (exists, size, _, _) = stat(path);
    if exists && size > SOFT_WRITE_SIZE {
        return soft_deny(
            state,
            &format!("write:{}", path),
            "Prefer Edit for existing files: Write re-emits the whole file (output tokens cost ~5x input).",
        );
    }
    Decision::Allow
}

/// Largest crossed threshold not yet fired; marks it and everything below as fired.
pub fn pick_nudge(tokens: i64, state: &mut State) -> Option<i64> {
    let crossed: Vec<i64> = NUDGE_THRESHOLDS.iter().copied().filter(|t| tokens >= *t).collect();
    let top = *crossed.iter().max()?;
    if state.nudged.contains(&top) {
        return None;
    }
    for t in crossed {
        if !state.nudged.contains(&t) {
            state.nudged.push(t);
        }
    }
    state.nudged.sort_unstable();
    Some(top)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn stat_none(_p: &str) -> (bool, u64, f64, usize) {
        (false, 0, 0.0, 0)
    }

    #[test]
    fn hard_denies_lockfile_cat() {
        let mut st = State::default();
        let d = check_bash("cat package-lock.json", &mut st, &stat_none, None);
        assert!(d.reason().unwrap().contains("Lockfile"));
    }

    #[test]
    fn hard_denies_unbounded_find_but_allows_filtered() {
        let mut st = State::default();
        assert!(check_bash("find . -type f", &mut st, &stat_none, None).is_deny());
        assert_eq!(
            check_bash("find . -name '*.rs' -maxdepth 2", &mut st, &stat_none, None),
            Decision::Allow
        );
    }

    #[test]
    fn soft_guard_is_deny_once() {
        let mut st = State::default();
        assert!(check_bash("npm install", &mut st, &stat_none, None).is_deny());
        assert_eq!(check_bash("npm install", &mut st, &stat_none, None), Decision::Allow);
    }

    #[test]
    fn bounded_verbose_command_is_allowed() {
        let mut st = State::default();
        assert_eq!(
            check_bash("pytest tests/ 2>&1 | tail -40", &mut st, &stat_none, None),
            Decision::Allow
        );
    }

    #[test]
    fn plain_commands_are_allowed() {
        let mut st = State::default();
        for cmd in ["ls -la", "git status", "echo hi", "cargo --version"] {
            assert_eq!(check_bash(cmd, &mut st, &stat_none, None), Decision::Allow, "{}", cmd);
        }
    }

    #[test]
    fn show_after_edit_is_nudged_once_then_allowed() {
        let mut st = State::default();
        st.edits.insert("/p/mod.py".into(), 111.0);
        let stat = |_p: &str| (true, 100u64, 111.0f64, 10usize);
        let resolve = |_n: &str| Some("/p/mod.py".to_string());
        let d = check_bash("python3 x/codemap.py show cap_grep", &mut st, &stat, Some(&resolve));
        assert!(d.reason().unwrap().contains("already in your context"));
        assert_eq!(
            check_bash("python3 x/codemap.py show cap_grep", &mut st, &stat, Some(&resolve)),
            Decision::Allow
        );
    }

    #[test]
    fn show_after_external_change_is_allowed() {
        let mut st = State::default();
        st.edits.insert("/p/mod.py".into(), 111.0);
        let stat = |_p: &str| (true, 100u64, 222.0f64, 10usize);
        let resolve = |_n: &str| Some("/p/mod.py".to_string());
        assert_eq!(
            check_bash("python3 x/codemap.py show f", &mut st, &stat, Some(&resolve)),
            Decision::Allow
        );
    }

    #[test]
    fn read_guards_cover_size_reread_and_edit() {
        let mut st = State::default();
        let big = |_p: &str| (true, 300_000u64, 1.0f64, 9_000usize);
        assert!(check_read(&ReadInput { path: "/p/huge.py", bounded: false }, &mut st, &big, None).is_deny());
        // bounded reads always pass
        assert_eq!(
            check_read(&ReadInput { path: "/p/huge.py", bounded: true }, &mut st, &big, None),
            Decision::Allow
        );
        let normal = |_p: &str| (true, 1_000u64, 5.0f64, 50usize);
        st.reads.insert("/p/a.py".into(), (5.0, true));
        assert!(check_read(&ReadInput { path: "/p/a.py", bounded: false }, &mut st, &normal, None).is_deny());
        st.edits.insert("/p/b.py".into(), 5.0);
        let d = check_read(&ReadInput { path: "/p/b.py", bounded: false }, &mut st, &normal, None);
        assert!(d.reason().unwrap().contains("Edit already applied"));
    }

    #[test]
    fn read_hint_points_at_codemap_when_available() {
        let mut st = State::default();
        let long = |_p: &str| (true, 40_000u64, 1.0f64, 900usize);
        let d = check_read(
            &ReadInput { path: "/p/long.py", bounded: false },
            &mut st,
            &long,
            Some("python3 codemap.py"),
        );
        let r = d.reason().unwrap();
        assert!(r.contains("outline"));
        assert!(r.contains("codemap.py"));
    }

    #[test]
    fn nudges_fire_once_per_threshold() {
        let mut st = State::default();
        assert_eq!(pick_nudge(105_000, &mut st), Some(100_000));
        assert_eq!(pick_nudge(106_000, &mut st), None);
        assert_eq!(pick_nudge(175_000, &mut st), Some(170_000));
    }

    #[test]
    fn disabled_state_allows_everything() {
        let mut st = State::default();
        st.enabled = false;
        assert_eq!(check_bash("cat package-lock.json", &mut st, &stat_none, None), Decision::Allow);
    }
}
