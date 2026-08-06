//! Hand-written scanners replacing the Python implementation's regexes.
//!
//! Only the shapes token-saver actually needs are implemented, which keeps the
//! crate dependency-free. Each function documents the pattern it replaces so the
//! Python tests remain the specification.

/// `\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])`
pub fn strip_ansi(text: &str) -> String {
    let b: Vec<char> = text.chars().collect();
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] != '\u{1b}' {
            out.push(b[i]);
            i += 1;
            continue;
        }
        let next = b.get(i + 1).copied();
        match next {
            // CSI: ESC [ params intermediates final
            Some('[') => {
                let mut j = i + 2;
                while j < b.len() && matches!(b[j], '0'..='9' | ';' | '?') {
                    j += 1;
                }
                while j < b.len() && ('\u{20}'..='\u{2f}').contains(&b[j]) {
                    j += 1;
                }
                if j < b.len() && ('\u{40}'..='\u{7e}').contains(&b[j]) {
                    i = j + 1;
                } else {
                    out.push(b[i]);
                    i += 1;
                }
            }
            // OSC: ESC ] ... BEL | ESC \
            Some(']') => {
                let mut j = i + 2;
                while j < b.len() && b[j] != '\u{7}' && b[j] != '\u{1b}' {
                    j += 1;
                }
                if j < b.len() && b[j] == '\u{7}' {
                    i = j + 1;
                } else if j + 1 < b.len() && b[j] == '\u{1b}' && b[j + 1] == '\\' {
                    i = j + 2;
                } else {
                    out.push(b[i]);
                    i += 1;
                }
            }
            // two-byte: ESC @..Z \ ].._
            Some(c) if ('\u{40}'..='\u{5a}').contains(&c) || c == '\\' || ('\u{5c}'..='\u{5f}').contains(&c) => {
                i += 2;
            }
            _ => {
                out.push(b[i]);
                i += 1;
            }
        }
    }
    out
}

/// `^\s*\(use "git [^"]+"[^)]*\.?\)\s*$` or `^no changes added to commit (use "git`
pub fn is_git_hint(line: &str) -> bool {
    let t = line.trim();
    if t.starts_with("no changes added to commit (use \"git") {
        return true;
    }
    if !t.starts_with("(use \"git ") || !t.ends_with(')') {
        return false;
    }
    // needs a closing quote for the git command
    t[10..].contains('"')
}

/// Replaces `VOLATILE_RE`: durations (`1.23s` / `4.5 ms`), hex addresses
/// (`0xdeadbeef`), clock times (`12:34:56`) and our own stash-log digests
/// (`0123456789.log`). Integers are deliberately left alone.
pub fn normalize_volatile(text: &str) -> String {
    let b: Vec<char> = text.chars().collect();
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    while i < b.len() {
        if let Some(n) = match_hex_addr(&b, i) {
            out.push('~');
            i = n;
            continue;
        }
        if let Some(n) = match_clock(&b, i) {
            out.push('~');
            i = n;
            continue;
        }
        if let Some(n) = match_duration(&b, i) {
            out.push('~');
            i = n;
            continue;
        }
        if let Some(n) = match_log_digest(&b, i) {
            out.push('~');
            i = n;
            continue;
        }
        out.push(b[i]);
        i += 1;
    }
    out
}

fn at_word_start(b: &[char], i: usize) -> bool {
    i == 0 || !(b[i - 1].is_ascii_alphanumeric() || b[i - 1] == '_' || b[i - 1] == '.')
}

/// `0x[0-9a-fA-F]{4,}`
fn match_hex_addr(b: &[char], i: usize) -> Option<usize> {
    if !at_word_start(b, i) || b.get(i)? != &'0' || !matches!(b.get(i + 1), Some('x')) {
        return None;
    }
    let mut j = i + 2;
    while j < b.len() && b[j].is_ascii_hexdigit() {
        j += 1;
    }
    (j - i - 2 >= 4).then_some(j)
}

/// `\d{2}:\d{2}:\d{2}`
fn match_clock(b: &[char], i: usize) -> Option<usize> {
    let two = |k: usize| -> bool {
        matches!(b.get(k), Some(c) if c.is_ascii_digit())
            && matches!(b.get(k + 1), Some(c) if c.is_ascii_digit())
    };
    if at_word_start(b, i)
        && two(i)
        && b.get(i + 2) == Some(&':')
        && two(i + 3)
        && b.get(i + 5) == Some(&':')
        && two(i + 6)
    {
        Some(i + 8)
    } else {
        None
    }
}

/// `\d+\.\d+\s?m?s\b`
fn match_duration(b: &[char], i: usize) -> Option<usize> {
    if !at_word_start(b, i) || !b.get(i)?.is_ascii_digit() {
        return None;
    }
    let mut j = i;
    while j < b.len() && b[j].is_ascii_digit() {
        j += 1;
    }
    if b.get(j) != Some(&'.') {
        return None;
    }
    j += 1;
    let frac = j;
    while j < b.len() && b[j].is_ascii_digit() {
        j += 1;
    }
    if j == frac {
        return None;
    }
    if b.get(j) == Some(&' ') {
        j += 1;
    }
    if b.get(j) == Some(&'m') {
        j += 1;
    }
    if b.get(j) != Some(&'s') {
        return None;
    }
    j += 1;
    // \b
    if matches!(b.get(j), Some(c) if c.is_ascii_alphanumeric() || *c == '_') {
        return None;
    }
    Some(j)
}

/// `[0-9a-f]{10}\.log\b`
fn match_log_digest(b: &[char], i: usize) -> Option<usize> {
    if !at_word_start(b, i) {
        return None;
    }
    let mut j = i;
    while j < b.len() && (b[j].is_ascii_digit() || ('a'..='f').contains(&b[j])) {
        j += 1;
    }
    if j - i != 10 {
        return None;
    }
    let tail: String = b.get(j..j + 4)?.iter().collect();
    if tail != ".log" {
        return None;
    }
    let k = j + 4;
    if matches!(b.get(k), Some(c) if c.is_ascii_alphanumeric() || *c == '_') {
        return None;
    }
    Some(k)
}

/// Splits a `path:line` prefix (`POINTER_RE = ([^\s:]+):(\d+)`), anchored at start.
pub fn pointer_prefix(line: &str) -> Option<(&str, &str)> {
    let colon = line.find(':')?;
    let path = &line[..colon];
    if path.is_empty() || path.chars().any(|c| c.is_whitespace()) {
        return None;
    }
    let rest = &line[colon + 1..];
    let end = rest
        .find(|c: char| !c.is_ascii_digit())
        .unwrap_or(rest.len());
    if end == 0 {
        return None;
    }
    Some((path, &rest[..end]))
}

/// `PROGRESS_LINE_RE` / `PROGRESS_SAFE_RE`. `safe_only` keeps everything that
/// could be diagnostic, folding only provably-boring lines.
pub fn is_progress_line(line: &str, safe_only: bool) -> bool {
    let t = line.trim_start();
    // pytest per-test results: `path::test NAME PASSED`
    if let Some(rest) = pytest_verdict(line) {
        if rest == "PASSED" || rest == "XPASS" {
            return true;
        }
        if !safe_only && rest == "SKIPPED" {
            return true;
        }
    }
    if line.starts_with("--- PASS:") {
        return true;
    }
    // `test util::t1 ... ok`
    if line.starts_with("test ") && line.ends_with(" ... ok") {
        return true;
    }
    // runner header noise
    if line.starts_with("cachedir:")
        || line.starts_with("rootdir:")
        || line.starts_with("plugins:")
        || line.starts_with("metadata:")
        || (line.starts_with("platform ") && line.contains(" -- "))
    {
        return true;
    }
    if safe_only {
        return false;
    }
    if t.starts_with('✓') || t.starts_with('√') {
        return true;
    }
    if line.starts_with("=== RUN") {
        return true;
    }
    for kw in ["Compiling ", "Checking ", "Fresh ", "Downloading ", "Downloaded "] {
        if t.starts_with(kw) {
            return true;
        }
    }
    false
}

fn pytest_verdict(line: &str) -> Option<&str> {
    let dc = line.find("::")?;
    if line[..dc].contains(char::is_whitespace) {
        return None;
    }
    let rest = &line[dc + 2..];
    let sp = rest.find(char::is_whitespace)?;
    let after = rest[sp..].trim_start();
    let word_end = after
        .find(char::is_whitespace)
        .unwrap_or(after.len());
    Some(&after[..word_end])
}

/// `^@@ -\d+(?:,\d+)? \+(\d+)` -> the new-file start line
pub fn diff_hunk_start(line: &str) -> Option<&str> {
    let rest = line.strip_prefix("@@ -")?;
    let plus = rest.find(" +")?;
    let after = &rest[plus + 2..];
    let end = after
        .find(|c: char| !c.is_ascii_digit())
        .unwrap_or(after.len());
    (end > 0).then(|| &after[..end])
}

/// `^diff --git a/\S+ b/(\S+)`
pub fn diff_file_name(line: &str) -> Option<&str> {
    let rest = line.strip_prefix("diff --git a/")?;
    let sp = rest.find(' ')?;
    let b = rest[sp + 1..].strip_prefix("b/")?;
    let end = b.find(char::is_whitespace).unwrap_or(b.len());
    (end > 0).then(|| &b[..end])
}

/// Banner shapes in pytest failure output.
pub fn tb_header(line: &str) -> Option<&str> {
    banner(line, '_')
}

pub fn tb_banner_eq(line: &str) -> Option<&str> {
    banner(line, '=')
}

fn banner(line: &str, ch: char) -> Option<&str> {
    let run = |s: &str| s.chars().take_while(|c| *c == ch).count();
    if run(line) < 5 {
        return None;
    }
    let trimmed = line.trim_matches(|c: char| c == ch || c == ' ');
    let tail_run = line.chars().rev().take_while(|c| *c == ch).count();
    if tail_run < 5 {
        return None;
    }
    Some(trimmed)
}

/// `^=+ short test summary info =+$`
pub fn is_tb_summary_header(line: &str) -> bool {
    tb_banner_eq(line).map(|t| t == "short test summary info").unwrap_or(false)
}

/// `^=+ .*(failed|passed|error).* =+$`
pub fn is_tb_end(line: &str) -> bool {
    match tb_banner_eq(line) {
        Some(t) => {
            let l = t.to_ascii_lowercase();
            l.contains("failed") || l.contains("passed") || l.contains("error")
        }
        None => false,
    }
}

/// `^\s{4}\s*(?![>E]\s)\S` — a source-echo line inside a traceback.
pub fn is_tb_source_echo(line: &str) -> bool {
    let indent = line.len() - line.trim_start().len();
    if indent < 4 {
        return false;
    }
    let t = line.trim_start();
    if t.is_empty() {
        return false;
    }
    let mut ch = t.chars();
    let first = ch.next().unwrap();
    let second = ch.next();
    if (first == '>' || first == 'E') && matches!(second, Some(c) if c.is_whitespace()) {
        return false;
    }
    true
}

/// `^-{5,}\s+Captured\s`
pub fn is_captured_header(line: &str) -> bool {
    let dashes = line.chars().take_while(|c| *c == '-').count();
    dashes >= 5 && line[dashes..].trim_start().starts_with("Captured ")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strips_csi_osc_and_two_byte_escapes() {
        assert_eq!(strip_ansi("\u{1b}[31mred\u{1b}[0m"), "red");
        assert_eq!(strip_ansi("\u{1b}]8;;http://x\u{7}link"), "link");
        assert_eq!(strip_ansi("a\u{1b}Mb"), "ab");
        assert_eq!(strip_ansi("plain"), "plain");
    }

    #[test]
    fn normalizes_only_volatile_numbers() {
        assert_eq!(normalize_volatile("took 1.23s"), "took ~");
        assert_eq!(normalize_volatile("took 45.6 ms"), "took ~");
        assert_eq!(normalize_volatile("at 0xdeadbeef"), "at ~");
        assert_eq!(normalize_volatile("at 12:34:56"), "at ~");
        assert_eq!(normalize_volatile("logs/0123456789.log"), "logs/~");
        // counts must survive
        assert_eq!(normalize_volatile("116 passed"), "116 passed");
        assert_eq!(normalize_volatile("117 passed"), "117 passed");
    }

    #[test]
    fn git_hint_detection() {
        assert!(is_git_hint("  (use \"git add <file>...\" to update)"));
        assert!(is_git_hint("no changes added to commit (use \"git add\")"));
        assert!(!is_git_hint("\tmodified:   foo.py"));
    }

    #[test]
    fn pointer_prefix_splits() {
        assert_eq!(pointer_prefix("src/a.py:12: match"), Some(("src/a.py", "12")));
        assert_eq!(pointer_prefix("no colon here"), None);
    }

    #[test]
    fn progress_lines_classified() {
        assert!(is_progress_line("t/a.py::test_x PASSED [ 5%]", true));
        assert!(!is_progress_line("t/a.py::test_x FAILED", true));
        assert!(is_progress_line("   Compiling serde v1.0", false));
        assert!(!is_progress_line("   Compiling serde v1.0", true));
        assert!(is_progress_line("plugins: cov-4.1", true));
    }

    #[test]
    fn diff_scanners() {
        assert_eq!(diff_hunk_start("@@ -10,4 +12,5 @@ def f():"), Some("12"));
        assert_eq!(diff_file_name("diff --git a/x/y.py b/x/y.py"), Some("x/y.py"));
        assert_eq!(diff_hunk_start("not a hunk"), None);
    }

    #[test]
    fn traceback_scanners() {
        assert_eq!(tb_header("_____ test_thing _____"), Some("test_thing"));
        assert!(is_tb_summary_header("=========== short test summary info ==========="));
        assert!(is_tb_end("======== 2 failed, 160 passed in 0.30s ========"));
        assert!(is_tb_source_echo("        st = fresh_state()"));
        assert!(!is_tb_source_echo("E       assert 1 == 2"));
        assert!(!is_tb_source_echo(">       call()"));
        assert!(is_captured_header("------- Captured stdout call -------"));
    }
}
