//! Output rewriting: the machinery that keeps oversized tool results out of context.
//!
//! Invariant (same as the Python implementation): every rewrite is lossless or
//! pointer-preserving. Dedup fires only on repeats identical up to volatile
//! numbers; progress collapse and diff caps always stash the full text first;
//! grep caps keep every location; truncation keeps the log path.

use crate::scan;
use std::collections::BTreeMap;

pub const REPEAT_MIN: usize = 4;
pub const DEDUP_MIN_CHARS: usize = 200;
pub const CAP_GLOB_LINES: usize = 40;
pub const CAP_GREP_LINES: usize = 60;
pub const GREP_FULL_LINES: usize = 5;
pub const GREP_POINTER_CHARS: usize = 600;

pub const DELTA_KEEP: usize = 8;
pub const DELTA_MAX_STORE: usize = 48_000;
pub const DELTA_MAX_RATIO: f64 = 0.35;

pub const DIFF_FULL_CHARS: usize = 500;
pub const DIFF_POINTER_CHARS: usize = 400;

pub const PROGRESS_MIN: usize = 5;

pub const TRUNC_TRIGGER: usize = 8_000;
pub const TRUNC_HEAD: usize = 3_000;
pub const TRUNC_TAIL: usize = 4_000;
pub const TRUNC_TRIGGER_OK: usize = 5_000;
pub const TRUNC_HEAD_OK: usize = 1_000;
pub const TRUNC_TAIL_OK: usize = 1_300;

/// Strip ANSI escapes, drop git's hint boilerplate, collapse runs of identical
/// non-blank lines. Returns (cleaned, chars_removed).
pub fn clean_output(text: &str) -> (String, usize) {
    let stripped = scan::strip_ansi(text);
    let lines: Vec<&str> = stripped
        .split('\n')
        .filter(|l| !scan::is_git_hint(l))
        .collect();
    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    let mut i = 0;
    while i < lines.len() {
        let mut j = i;
        while j < lines.len() && lines[j] == lines[i] {
            j += 1;
        }
        let run = j - i;
        let marker = format!("… [token-saver] line above repeated {}x", run);
        // Collapse only when the marker is actually shorter than what it replaces.
        if run >= REPEAT_MIN
            && !lines[i].trim().is_empty()
            && (run - 1) * (lines[i].chars().count() + 1) > marker.chars().count()
        {
            out.push(lines[i].to_string());
            out.push(marker);
        } else {
            for l in &lines[i..j] {
                out.push((*l).to_string());
            }
        }
        i = j;
    }
    let collapsed = out.join("\n");
    let removed = text.chars().count().saturating_sub(collapsed.chars().count());
    (collapsed, removed)
}

/// Byte-identical (up to volatile numbers) repeat of the same command's output.
/// Returns the one-line replacement when it fires.
pub fn dedup_output(text: &str, prev_key: Option<&str>) -> (Option<String>, String) {
    let key = digest(&scan::normalize_volatile(text));
    if text.chars().count() < DEDUP_MIN_CHARS {
        return (None, key);
    }
    if prev_key == Some(key.as_str()) {
        let lines = text.matches('\n').count() + 1;
        return (
            Some(format!(
                "[token-saver] identical to the previous run ({} lines, {}KB, timings normalized).",
                lines,
                text.len() / 1000
            )),
            key,
        );
    }
    (None, key)
}

/// Same command re-run with a small drift -> only the changed lines.
/// Removed blocks are anchored by their first line (that content was the previous
/// run's output, already in context), additions are shown in full.
pub fn delta_output(text: &str, prev: Option<&str>) -> Option<String> {
    let prev = prev?;
    if prev == text {
        return None;
    }
    let old: Vec<&str> = prev.split('\n').collect();
    let new: Vec<&str> = text.split('\n').collect();
    let old_n: Vec<String> = old.iter().map(|l| scan::normalize_volatile(l)).collect();
    let new_n: Vec<String> = new.iter().map(|l| scan::normalize_volatile(l)).collect();

    let ops = diff_ops(&old_n, &new_n);
    let mut removed_blocks: Vec<(&str, usize)> = Vec::new();
    let mut n_removed = 0usize;
    let mut added: Vec<&str> = Vec::new();
    for op in &ops {
        match *op {
            Op::Delete(i1, i2) => {
                removed_blocks.push((old[i1], i2 - i1));
                n_removed += i2 - i1;
            }
            Op::Insert(j1, j2) => added.extend_from_slice(&new[j1..j2]),
            Op::Replace(i1, i2, j1, j2) => {
                removed_blocks.push((old[i1], i2 - i1));
                n_removed += i2 - i1;
                added.extend_from_slice(&new[j1..j2]);
            }
            Op::Equal(..) => {}
        }
    }
    if removed_blocks.is_empty() && added.is_empty() {
        return None;
    }
    if added.len() as f64 > DELTA_MAX_RATIO * old.len().max(new.len()) as f64 {
        return None;
    }
    let mut parts = vec![format!(
        "[token-saver] drift vs previous run (+{} -{} lines):",
        added.len(),
        n_removed
    )];
    for (first, size) in removed_blocks {
        if size > 1 {
            parts.push(format!("- {} … (+{} more removed)", first, size - 1));
        } else {
            parts.push(format!("- {}", first));
        }
    }
    for l in added {
        parts.push(format!("+ {}", l));
    }
    let repl = parts.join("\n");
    (repl.len() < text.len()).then_some(repl)
}

#[derive(Debug, PartialEq)]
enum Op {
    Equal(usize, usize, usize, usize),
    Delete(usize, usize),
    Insert(usize, usize),
    Replace(usize, usize, usize, usize),
}

/// Longest-common-subsequence opcodes over lines. Inputs are hook outputs (a few
/// thousand lines at most) and the caller bounds stored size, so the quadratic
/// LCS table is acceptable; larger inputs fall back to a whole-block replace.
fn diff_ops(a: &[String], b: &[String]) -> Vec<Op> {
    const MAX_CELLS: usize = 4_000_000;
    if a.len() * b.len() > MAX_CELLS {
        return vec![Op::Replace(0, a.len(), 0, b.len())];
    }
    let (n, m) = (a.len(), b.len());
    let mut dp = vec![0u32; (n + 1) * (m + 1)];
    let idx = |i: usize, j: usize| i * (m + 1) + j;
    for i in (0..n).rev() {
        for j in (0..m).rev() {
            dp[idx(i, j)] = if a[i] == b[j] {
                dp[idx(i + 1, j + 1)] + 1
            } else {
                dp[idx(i + 1, j)].max(dp[idx(i, j + 1)])
            };
        }
    }
    let mut ops = Vec::new();
    let (mut i, mut j) = (0usize, 0usize);
    while i < n && j < m {
        if a[i] == b[j] {
            let (si, sj) = (i, j);
            while i < n && j < m && a[i] == b[j] {
                i += 1;
                j += 1;
            }
            ops.push(Op::Equal(si, i, sj, j));
        } else {
            let (si, sj) = (i, j);
            while i < n && j < m && a[i] != b[j] {
                if dp[idx(i + 1, j)] >= dp[idx(i, j + 1)] {
                    i += 1;
                } else {
                    j += 1;
                }
            }
            match (i > si, j > sj) {
                (true, true) => ops.push(Op::Replace(si, i, sj, j)),
                (true, false) => ops.push(Op::Delete(si, i)),
                (false, true) => ops.push(Op::Insert(sj, j)),
                (false, false) => break,
            }
        }
    }
    if i < n && j < m {
        ops.push(Op::Replace(i, n, j, m));
    } else if i < n {
        ops.push(Op::Delete(i, n));
    } else if j < m {
        ops.push(Op::Insert(j, m));
    }
    ops
}

/// Fold per-item progress lines into one counted marker. `safe_only` is the
/// failure-output mode: it folds only provably-non-diagnostic lines.
pub fn collapse_progress(text: &str, log_path: &str, safe_only: bool) -> (String, usize) {
    let mut kept: Vec<String> = Vec::new();
    let mut marker_at: Option<usize> = None;
    let mut removed = 0usize;
    for line in text.split('\n') {
        if scan::is_progress_line(line, safe_only) {
            if marker_at.is_none() {
                marker_at = Some(kept.len());
                kept.push(String::new());
            }
            removed += 1;
        } else {
            kept.push(line.to_string());
        }
    }
    if removed < PROGRESS_MIN {
        return (text.to_string(), 0);
    }
    if let Some(at) = marker_at {
        kept[at] = format!(
            "… [token-saver] {} progress lines folded — full list: {}",
            removed, log_path
        );
    }
    let out = kept.join("\n");
    if out.len() >= text.len() {
        return (text.to_string(), 0);
    }
    (out, removed)
}

/// Fold pytest-style failure noise: source-echo lines (recoverable from the kept
/// file:line pointer) and the short-summary section (a verbatim repeat).
/// Everything diagnostic — `>` expressions, `E` lines, pointers, captured output,
/// tallies — survives.
pub fn fold_tracebacks(text: &str, log_path: &str) -> (String, usize) {
    let mut kept: Vec<String> = Vec::new();
    let mut removed = 0usize;
    let mut in_tb = false;
    let mut in_summary = false;
    let mut marker_at: Option<usize> = None;

    for line in text.split('\n') {
        if scan::is_tb_summary_header(line) {
            in_summary = true;
            removed += 1;
            continue;
        }
        if in_summary {
            if scan::is_tb_end(line) {
                in_summary = false;
                kept.push(line.to_string());
            } else {
                removed += 1;
            }
            continue;
        }
        if let Some(name) = scan::tb_header(line) {
            in_tb = true;
            if line.chars().count() > name.chars().count() + 8 {
                removed += 1;
                kept.push(format!("__ {} __", name));
            } else {
                kept.push(line.to_string());
            }
            continue;
        }
        if let Some(inner) = scan::tb_banner_eq(line) {
            if line.chars().count() > inner.chars().count() + 8 {
                removed += 1;
                kept.push(if inner.is_empty() {
                    "==".to_string()
                } else {
                    format!("== {} ==", inner)
                });
                continue;
            }
        }
        if scan::is_captured_header(line) {
            in_tb = false; // captured output is diagnostic; never fold it
            kept.push(line.to_string());
            continue;
        }
        if in_tb && scan::is_tb_source_echo(line) {
            if marker_at.is_none() {
                marker_at = Some(kept.len());
                kept.push(String::new());
            }
            removed += 1;
            continue;
        }
        kept.push(line.to_string());
    }
    if removed < 3 {
        return (text.to_string(), 0);
    }
    let note = format!(
        "… [token-saver] {} source-echo/summary-repeat lines folded — full: {}",
        removed, log_path
    );
    match marker_at {
        Some(at) => kept[at] = note,
        None => kept.push(note),
    }
    let out = kept.join("\n");
    if out.len() >= text.len() {
        return (text.to_string(), 0);
    }
    (out, removed)
}

/// `[10,11,12,15] -> "10-12,15"`
pub fn line_ranges(nums: &[&str]) -> String {
    let mut out: Vec<String> = Vec::new();
    let mut start: Option<i64> = None;
    let mut prev: i64 = 0;
    for n in nums {
        let v: i64 = match n.parse() {
            Ok(v) => v,
            Err(_) => continue,
        };
        match start {
            None => {
                start = Some(v);
                prev = v;
            }
            Some(s) => {
                if v == prev + 1 {
                    prev = v;
                } else {
                    out.push(if prev > s {
                        format!("{}-{}", s, prev)
                    } else {
                        format!("{}", s)
                    });
                    start = Some(v);
                    prev = v;
                }
            }
        }
    }
    if let Some(s) = start {
        out.push(if prev > s {
            format!("{}-{}", s, prev)
        } else {
            format!("{}", s)
        });
    }
    out.join(",")
}

pub fn cap_lines(text: &str, max_lines: usize) -> (String, usize) {
    let body = text.trim_end_matches('\n');
    let lines: Vec<&str> = body.split('\n').collect();
    if lines.len() <= max_lines {
        return (text.to_string(), 0);
    }
    let omitted = lines.len() - max_lines;
    let capped = format!(
        "{}\n… [token-saver] +{} more lines omitted — narrow the query for the rest.",
        lines[..max_lines].join("\n"),
        omitted
    );
    (capped, omitted)
}

/// Keep the first matches with their text; reduce the rest to per-file
/// `path:ranges` pointers. Every location survives up to the pointer budget.
pub fn cap_grep(text: &str, full_lines: usize, pointer_chars: usize) -> (String, usize) {
    let body = text.trim_end_matches('\n');
    let lines: Vec<&str> = body.split('\n').collect();
    if lines.len() <= full_lines {
        return (text.to_string(), 0);
    }
    let (head, tail) = lines.split_at(full_lines);
    let mut order: Vec<&str> = Vec::new();
    let mut groups: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
    for l in tail {
        match scan::pointer_prefix(l) {
            Some((path, num)) => {
                if !groups.contains_key(path) {
                    order.push(path);
                }
                groups.entry(path).or_default().push(num);
            }
            None => return cap_lines(text, CAP_GREP_LINES), // unknown format: plain cap
        }
    }
    let parts: Vec<String> = order
        .iter()
        .map(|p| format!("{}:{}", p, line_ranges(&groups[p])))
        .collect();
    let mut pointers = parts.join(" ");
    if pointers.len() > pointer_chars {
        let mut kept: Vec<&String> = Vec::new();
        let mut used = 0usize;
        for p in &parts {
            if used + p.len() > pointer_chars {
                break;
            }
            used += p.len() + 1;
            kept.push(p);
        }
        pointers = format!(
            "{} … (+{} more files — narrow the pattern)",
            kept.iter().map(|s| s.as_str()).collect::<Vec<_>>().join(" "),
            parts.len() - kept.len()
        );
    }
    let capped = format!(
        "{}\n… [token-saver] +{} more matches, pointers only: {}",
        head.join("\n"),
        tail.len(),
        pointers
    );
    (capped, tail.len())
}

pub fn looks_like_diff(text: &str) -> bool {
    let head: String = text.chars().take(2_000).collect();
    head.starts_with("diff --git")
        || head.starts_with("--- ")
        || (head.contains("\n+++ ") && head.contains("\n@@ -"))
}

/// Keep leading hunks verbatim; every remaining hunk survives as a `file:@line`
/// pointer. Blind head+tail truncation would silently drop middle hunks.
pub fn cap_diff(
    text: &str,
    log_path: &str,
    full_chars: usize,
    pointer_chars: usize,
) -> (String, usize) {
    if text.len() <= full_chars {
        return (text.to_string(), 0);
    }
    let body = text.trim_end_matches('\n');
    let mut out: Vec<String> = Vec::new();
    let mut used = 0usize;
    let mut pointers: Vec<(String, String)> = Vec::new();
    let mut cur_file = String::from("?");
    let mut verbatim = true;

    for line in body.split('\n') {
        if let Some(f) = scan::diff_file_name(line) {
            cur_file = f.to_string();
        }
        let hunk = scan::diff_hunk_start(line);
        if verbatim && hunk.is_some() && used + line.len() > full_chars {
            verbatim = false; // degrade at a hunk boundary so kept hunks stay whole
        } else if verbatim && used > full_chars * 3 / 2 {
            verbatim = false; // one giant hunk: cut mid-hunk rather than keep it all
            out.push("… [token-saver] rest of this hunk only in the full diff".to_string());
        }
        if verbatim {
            out.push(line.to_string());
            used += line.len() + 1;
        } else if let Some(start) = hunk {
            pointers.push((cur_file.clone(), start.to_string()));
        }
    }
    if verbatim {
        return (text.to_string(), 0); // nothing was degraded
    }
    if pointers.is_empty() {
        let capped = format!(
            "{}\n… [token-saver] diff truncated — full diff: {}",
            out.join("\n"),
            log_path
        );
        return (capped, 0);
    }
    let mut order: Vec<String> = Vec::new();
    let mut grouped: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for (f, s) in &pointers {
        if !grouped.contains_key(f) {
            order.push(f.clone());
        }
        grouped.entry(f.clone()).or_default().push(s.clone());
    }
    let parts: Vec<String> = order
        .iter()
        .map(|f| format!("{}:@{}", f, grouped[f].join(",@")))
        .collect();
    let mut plist = parts.join(" ");
    if plist.len() > pointer_chars {
        let mut kept: Vec<&String> = Vec::new();
        let mut n = 0usize;
        for p in &parts {
            if n + p.len() > pointer_chars {
                break;
            }
            n += p.len() + 1;
            kept.push(p);
        }
        plist = format!(
            "{} … (+{} more files)",
            kept.iter().map(|s| s.as_str()).collect::<Vec<_>>().join(" "),
            parts.len() - kept.len()
        );
    }
    let capped = format!(
        "{}\n… [token-saver] +{} hunks as pointers (full diff: {}): {}",
        out.join("\n"),
        pointers.len(),
        log_path,
        plist
    );
    (capped, pointers.len())
}

/// head + notice + tail, always cutting on line boundaries.
pub fn truncate_output(
    text: &str,
    log_path: &str,
    trigger: usize,
    head: usize,
    tail: usize,
) -> (String, bool) {
    if text.len() <= trigger {
        return (text.to_string(), false);
    }
    let head_cut = floor_boundary(text, head);
    let mut head_part = &text[..head_cut];
    if let Some(nl) = head_part.rfind('\n') {
        head_part = &head_part[..nl];
    }
    let tail_cut = ceil_boundary(text, text.len().saturating_sub(tail));
    let mut tail_part = &text[tail_cut..];
    if let Some(nl) = tail_part.find('\n') {
        tail_part = &tail_part[nl + 1..];
    }
    let omitted = text.matches('\n').count()
        - head_part.matches('\n').count()
        - tail_part.matches('\n').count();
    let marker = format!(
        "\n… [token-saver] {} lines ({}KB) truncated — full output: {}\n",
        omitted,
        text.len() / 1000,
        log_path
    );
    (format!("{}{}{}", head_part, marker, tail_part), true)
}

fn floor_boundary(s: &str, mut i: usize) -> usize {
    if i >= s.len() {
        return s.len();
    }
    while i > 0 && !s.is_char_boundary(i) {
        i -= 1;
    }
    i
}

fn ceil_boundary(s: &str, mut i: usize) -> usize {
    while i < s.len() && !s.is_char_boundary(i) {
        i += 1;
    }
    i
}

/// FNV-1a — enough for "did this exact output repeat", and dependency-free.
pub fn digest(text: &str) -> String {
    let mut h: u64 = 0xcbf29ce484222325;
    for b in text.as_bytes() {
        h ^= *b as u64;
        h = h.wrapping_mul(0x100000001b3);
    }
    format!("{:016x}", h)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clean_collapses_repeats_and_drops_git_hints() {
        let w = "warning: unused variable `x` in a fairly long line";
        let text = format!(
            "{w}\n{w}\n{w}\n{w}\n{w}\n  (use \"git add <f>\" to stage)\ndone",
            w = w
        );
        let text = text.as_str();
        let (out, removed) = clean_output(text);
        assert!(out.contains("repeated 5x"));
        assert!(!out.contains("use \"git add"));
        assert!(out.contains("done"));
        assert!(removed > 0);
    }

    #[test]
    fn clean_keeps_short_runs() {
        let text = "a\na\nb";
        let (out, _) = clean_output(text);
        assert_eq!(out, text);
    }

    #[test]
    fn dedup_fires_on_timing_only_difference() {
        let a = format!("{}\nran in 1.20s", "x".repeat(300));
        let b = format!("{}\nran in 1.44s", "x".repeat(300));
        let (_, key) = dedup_output(&a, None);
        let (repl, _) = dedup_output(&b, Some(&key));
        assert!(repl.unwrap().contains("identical to the previous run"));
    }

    #[test]
    fn dedup_never_masks_count_changes() {
        let a = format!("116 passed\n{}", "x".repeat(300));
        let b = format!("117 passed\n{}", "x".repeat(300));
        let (_, key) = dedup_output(&a, None);
        let (repl, _) = dedup_output(&b, Some(&key));
        assert!(repl.is_none());
    }

    #[test]
    fn delta_shows_only_drift() {
        let base: Vec<String> = (0..40).map(|i| format!("stable {}", i)).collect();
        let a = format!("{}\nmodified: one.py", base.join("\n"));
        let b = format!("{}\nmodified: one.py\nmodified: two.py", base.join("\n"));
        let out = delta_output(&b, Some(&a)).unwrap();
        assert!(out.contains("two.py"));
        assert!(!out.contains("stable 5"));
        assert!(out.contains("+1 -0"));
    }

    #[test]
    fn delta_anchors_big_removals() {
        let stable: Vec<String> = (0..60).map(|i| format!("keep {}", i)).collect();
        let gone: Vec<String> = (0..40).map(|i| format!("FAILED trace {}", i)).collect();
        let a = format!("{}\n{}", stable.join("\n"), gone.join("\n"));
        let b = format!("{}\nnow it passes", stable.join("\n"));
        let out = delta_output(&b, Some(&a)).unwrap();
        assert!(out.contains("now it passes"));
        assert!(out.contains("FAILED trace 0"));
        assert!(!out.contains("FAILED trace 25"));
        assert!(out.contains("+39 more removed"));
    }

    #[test]
    fn delta_skips_full_rewrites() {
        let a: Vec<String> = (0..30).map(|i| format!("aaa {}", i)).collect();
        let b: Vec<String> = (0..30).map(|i| format!("bbb {}", i)).collect();
        assert!(delta_output(&b.join("\n"), Some(&a.join("\n"))).is_none());
    }

    #[test]
    fn progress_collapse_keeps_summary_and_failures() {
        let mut lines = vec!["collected 30 items".to_string()];
        for i in 0..30 {
            lines.push(format!("tests/t.py::test_{} PASSED", i));
        }
        lines.push("tests/t.py::test_bad FAILED".to_string());
        lines.push("1 failed, 30 passed in 0.5s".to_string());
        let text = lines.join("\n");
        let (out, n) = collapse_progress(&text, "/l.log", false);
        assert_eq!(n, 30);
        assert!(out.contains("collected 30 items"));
        assert!(out.contains("test_bad FAILED"));
        assert!(out.contains("1 failed, 30 passed"));
        assert!(!out.contains("::test_7 "));
        assert!(out.contains("/l.log"));
    }

    #[test]
    fn traceback_fold_keeps_diagnostics() {
        let text = "\
=================================== FAILURES ===================================
_______________________ test_thing ________________________

    def test_thing():
        st = fresh_state()
>       assert go(st) is None
E       AssertionError: assert 'x' is None

tests/test_x.py:210: AssertionError
=========================== short test summary info ============================
FAILED tests/test_x.py::test_thing - AssertionError: assert 'x' is None
========================= 1 failed, 160 passed in 0.30s ========================";
        let (out, n) = fold_tracebacks(text, "/l.log");
        assert!(n > 0);
        assert!(out.contains("E       AssertionError"));
        assert!(out.contains(">       assert go(st) is None"));
        assert!(out.contains("tests/test_x.py:210"));
        assert!(!out.contains("st = fresh_state()"));
        assert!(out.contains("1 failed, 160 passed"));
    }

    #[test]
    fn grep_cap_keeps_every_location_as_ranges() {
        let text: String = (0..100)
            .map(|i| format!("src/f{}.py:{}: some matched content here", i / 10, i))
            .collect::<Vec<_>>()
            .join("\n");
        let (out, omitted) = cap_grep(&text, GREP_FULL_LINES, GREP_POINTER_CHARS);
        assert_eq!(omitted, 100 - GREP_FULL_LINES);
        assert!(out.contains("src/f1.py:"));
        assert!(out.len() < text.len());
    }

    #[test]
    fn line_ranges_compresses_runs() {
        assert_eq!(line_ranges(&["10", "11", "12", "15"]), "10-12,15");
        assert_eq!(line_ranges(&["3"]), "3");
    }

    #[test]
    fn diff_cap_keeps_every_hunk_pointer() {
        let mut parts = Vec::new();
        for f in 0..3 {
            parts.push(format!("diff --git a/f{}.py b/f{}.py", f, f));
            parts.push(format!("--- a/f{}.py", f));
            parts.push(format!("+++ b/f{}.py", f));
            for h in 0..6 {
                let start = 5 + h * 40;
                parts.push(format!("@@ -{},3 +{},9 @@", start, start));
                for k in 0..9 {
                    parts.push(format!("+    added_{}_{}_{} = compute({})", f, h, k, k));
                }
            }
        }
        let text = parts.join("\n");
        let (out, n) = cap_diff(&text, "/d.log", DIFF_FULL_CHARS, DIFF_POINTER_CHARS);
        assert!(n > 0);
        assert!(out.len() < text.len() / 2);
        assert!(out.contains("@@ -5,3 +5,9 @@"));
        assert!(out.contains("f1.py:@") || out.contains("more files"));
        assert!(out.contains("/d.log"));
    }

    #[test]
    fn truncate_keeps_log_pointer_and_boundaries() {
        let text: String = (0..500)
            .map(|i| format!("line {}: {}", i, "z".repeat(80)))
            .collect::<Vec<_>>()
            .join("\n");
        let (out, cut) = truncate_output(&text, "/full.log", TRUNC_TRIGGER_OK, TRUNC_HEAD_OK, TRUNC_TAIL_OK);
        assert!(cut);
        assert!(out.contains("full output: /full.log"));
        assert!(out.len() < text.len() / 3);
    }

    #[test]
    fn truncate_handles_multibyte_boundaries() {
        let text: String = (0..500).map(|i| format!("行 {} の内容です", i)).collect::<Vec<_>>().join("\n");
        let (out, cut) = truncate_output(&text, "/f.log", TRUNC_TRIGGER_OK, TRUNC_HEAD_OK, TRUNC_TAIL_OK);
        assert!(cut);
        assert!(out.contains("token-saver"));
    }
}
