//! Session token audit: where the tokens actually went.
//!
//! Reads the transcript JSONL and reports the heaviest tool results, per-tool
//! totals, cache efficiency and re-read files. Estimates are chars/4 — good
//! enough to rank offenders, which is the only thing the report is used for.

use crate::json::{parse, Json};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

#[derive(Debug, Default)]
pub struct Audit {
    pub turns: u64,
    pub output_tokens: i64,
    pub input_fresh: i64,
    pub cache_read: i64,
    pub cache_creation: i64,
    pub context_now: Option<i64>,
    pub tool_calls: BTreeMap<String, u64>,
    pub tool_result_tokens: BTreeMap<String, i64>,
    /// (estimated tokens, tool name, brief)
    pub top_results: Vec<(i64, String, String)>,
    pub rereads: BTreeMap<String, u64>,
}

fn brief(tool_input: &Json) -> String {
    let v = ["file_path", "command", "pattern", "prompt"]
        .iter()
        .find_map(|k| tool_input.get(k).and_then(|x| x.as_str()))
        .unwrap_or("");
    let squashed = v.split_whitespace().collect::<Vec<_>>().join(" ");
    let chars: Vec<char> = squashed.chars().collect();
    if chars.len() > 60 {
        format!("{}…", chars[..60].iter().collect::<String>())
    } else {
        squashed
    }
}

/// Text length of a tool_result block, whatever shape the content takes.
fn result_chars(block: &Json) -> usize {
    match block.get("content") {
        Some(Json::Str(s)) => s.chars().count(),
        Some(Json::Arr(items)) => items
            .iter()
            .map(|it| it.get("text").and_then(|t| t.as_str()).map(|s| s.chars().count()).unwrap_or(0))
            .sum(),
        _ => 0,
    }
}

pub fn analyze(lines: impl Iterator<Item = String>) -> Audit {
    let mut a = Audit::default();
    let mut use_index: BTreeMap<String, (String, String)> = BTreeMap::new();

    for line in lines {
        let obj = match parse(&line) {
            Some(o) => o,
            None => continue,
        };
        let msg = obj.get("message");
        let usage = msg.and_then(|m| m.get("usage"));
        let is_assistant = obj.get("type").and_then(|t| t.as_str()) == Some("assistant");

        if is_assistant {
            if let Some(u) = usage {
                if u.get("input_tokens").is_some() {
                    let g = |k: &str| u.get(k).and_then(|x| x.as_f64()).unwrap_or(0.0) as i64;
                    a.turns += 1;
                    a.output_tokens += g("output_tokens");
                    a.input_fresh += g("input_tokens");
                    a.cache_read += g("cache_read_input_tokens");
                    a.cache_creation += g("cache_creation_input_tokens");
                    a.context_now = Some(
                        g("input_tokens") + g("cache_read_input_tokens") + g("cache_creation_input_tokens"),
                    );
                }
            }
        }

        let content = match msg.and_then(|m| m.get("content")).and_then(|c| c.as_arr()) {
            Some(c) => c,
            None => continue,
        };
        for block in content {
            match block.get("type").and_then(|t| t.as_str()) {
                Some("tool_use") => {
                    let name = block.get("name").and_then(|n| n.as_str()).unwrap_or("?").to_string();
                    let empty = Json::Obj(Default::default());
                    let tin = block.get("input").unwrap_or(&empty);
                    *a.tool_calls.entry(name.clone()).or_insert(0) += 1;
                    if let Some(id) = block.get("id").and_then(|i| i.as_str()) {
                        use_index.insert(id.to_string(), (name.clone(), brief(tin)));
                    }
                    if name == "Read" {
                        if let Some(p) = tin.get("file_path").and_then(|x| x.as_str()) {
                            *a.rereads.entry(p.to_string()).or_insert(0) += 1;
                        }
                    }
                }
                Some("tool_result") => {
                    let est = (result_chars(block) / 4) as i64;
                    let id = block.get("tool_use_id").and_then(|i| i.as_str()).unwrap_or("");
                    let (name, b) = use_index
                        .get(id)
                        .cloned()
                        .unwrap_or_else(|| ("?".to_string(), String::new()));
                    *a.tool_result_tokens.entry(name.clone()).or_insert(0) += est;
                    a.top_results.push((est, name, b));
                }
                _ => {}
            }
        }
    }
    a.top_results.sort_by(|x, y| y.0.cmp(&x.0));
    a.top_results.truncate(10);
    a.rereads.retain(|_, n| *n > 1);
    a
}

fn k(n: i64) -> String {
    if n >= 1000 {
        format!("{:.1}k", n as f64 / 1000.0)
    } else {
        n.to_string()
    }
}

pub fn render_report(a: &Audit) -> String {
    let mut lines = vec!["== token-saver audit ==".to_string()];
    lines.push(format!(
        "turns={}  context_now={}  output={}",
        a.turns,
        a.context_now.map(k).unwrap_or_else(|| "?".into()),
        k(a.output_tokens)
    ));
    let total_in = a.input_fresh + a.cache_read + a.cache_creation;
    if total_in > 0 {
        let hit = 100 * a.cache_read / total_in;
        lines.push(format!(
            "input: fresh={} cache_read={} ({}% hit) cache_write={}",
            k(a.input_fresh),
            k(a.cache_read),
            hit,
            k(a.cache_creation)
        ));
    }
    lines.push("-- tool result tokens (est) --".to_string());
    let mut by_tokens: Vec<(&String, &i64)> = a.tool_result_tokens.iter().collect();
    by_tokens.sort_by(|x, y| y.1.cmp(x.1));
    for (name, tok) in by_tokens {
        lines.push(format!(
            "  {:<12} {:>8}  ({} calls)",
            name,
            k(*tok),
            a.tool_calls.get(name).copied().unwrap_or(0)
        ));
    }
    lines.push("-- heaviest results --".to_string());
    for (est, name, b) in &a.top_results {
        lines.push(format!("  {:>7}  {:<10} {}", k(*est), name, b));
    }
    if !a.rereads.is_empty() {
        lines.push("-- re-read files --".to_string());
        let mut rr: Vec<(&String, &u64)> = a.rereads.iter().collect();
        rr.sort_by(|x, y| y.1.cmp(x.1));
        for (p, n) in rr {
            lines.push(format!("  {}x  {}", n, p));
        }
    }
    lines.join("\n")
}

/// Newest transcript for this project, using Claude Code's per-project directory.
pub fn find_transcript(cwd: &Path) -> Option<PathBuf> {
    let home = std::env::var("HOME").ok()?;
    let slug: String = cwd
        .to_string_lossy()
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '-' { c } else { '-' })
        .collect();
    let dir = Path::new(&home).join(".claude").join("projects").join(&slug);
    let mut best: Option<(std::time::SystemTime, PathBuf)> = None;
    for e in std::fs::read_dir(dir).ok()?.flatten() {
        let p = e.path();
        if p.extension().and_then(|s| s.to_str()) != Some("jsonl") {
            continue;
        }
        let mtime = e.metadata().ok().and_then(|m| m.modified().ok())?;
        if best.as_ref().map(|(t, _)| mtime > *t).unwrap_or(true) {
            best = Some((mtime, p));
        }
    }
    best.map(|(_, p)| p)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn transcript() -> Vec<String> {
        vec![
            r#"{"type":"assistant","message":{"usage":{"input_tokens":10,"output_tokens":5,"cache_read_input_tokens":1000,"cache_creation_input_tokens":100},"content":[{"type":"tool_use","id":"u1","name":"Read","input":{"file_path":"/p/big.py"}}]}}"#.to_string(),
            r#"{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"u1","content":"AAAAAAAA"}]}}"#.to_string(),
            r#"{"type":"assistant","message":{"usage":{"input_tokens":20,"output_tokens":8,"cache_read_input_tokens":2000,"cache_creation_input_tokens":0},"content":[{"type":"tool_use","id":"u2","name":"Read","input":{"file_path":"/p/big.py"}}]}}"#.to_string(),
            r#"{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"u2","content":[{"text":"BBBB"}]}]}}"#.to_string(),
            "not json at all".to_string(),
        ]
    }

    #[test]
    fn analyze_counts_turns_usage_and_results() {
        let a = analyze(transcript().into_iter());
        assert_eq!(a.turns, 2);
        assert_eq!(a.output_tokens, 13);
        assert_eq!(a.cache_read, 3000);
        assert_eq!(a.context_now, Some(2020));
        assert_eq!(a.tool_calls.get("Read"), Some(&2));
        assert_eq!(a.tool_result_tokens.get("Read"), Some(&3)); // (8 + 4) / 4
    }

    #[test]
    fn analyze_flags_rereads_only_when_repeated() {
        let a = analyze(transcript().into_iter());
        assert_eq!(a.rereads.get("/p/big.py"), Some(&2));
        let single = analyze(vec![transcript()[0].clone()].into_iter());
        assert!(single.rereads.is_empty());
    }

    #[test]
    fn report_renders_all_sections() {
        let out = render_report(&analyze(transcript().into_iter()));
        assert!(out.contains("token-saver audit"));
        assert!(out.contains("turns=2"));
        assert!(out.contains("% hit"));
        assert!(out.contains("heaviest results"));
        assert!(out.contains("re-read files"));
        assert!(out.contains("/p/big.py"));
    }

    #[test]
    fn brief_squashes_and_truncates() {
        let j = parse(r#"{"command":"echo    a\n   b"}"#).unwrap();
        assert_eq!(brief(&j), "echo a b");
        let long = format!(r#"{{"command":"{}"}}"#, "x".repeat(100));
        assert!(brief(&parse(&long).unwrap()).ends_with('…'));
    }

    #[test]
    fn survives_garbage_lines() {
        let a = analyze(vec!["".to_string(), "{".to_string(), "null".to_string()].into_iter());
        assert_eq!(a.turns, 0);
    }
}
