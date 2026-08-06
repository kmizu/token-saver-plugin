//! Code map: a lightweight code graph. Symbols = nodes, project-internal calls =
//! edges. Querying it costs a few lines; reading files costs thousands of tokens.
//!
//! Calls are stored raw; project-internal filtering happens at query time, so an
//! mtime-incremental index never goes stale against definitions in other files.
//! Bump MAP_VERSION whenever the stored shape changes — stale caches are reused
//! by mtime and would silently keep the old shape.

use crate::json::Json;
use crate::state::runtime_base_dir;
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};

pub const MAP_VERSION: i64 = 4; // v4: Rust implementation, same shape as Python v3
pub const MAX_FILE_SIZE: u64 = 1_000_000;
pub const MAX_FILES: usize = 5_000;
pub const OVERVIEW_PER_FILE: usize = 4;

#[derive(Debug, Clone, PartialEq)]
pub struct Symbol {
    pub kind: String,
    pub name: String,
    pub line: usize,
    pub parent: Option<String>,
    pub sig: String,
    pub end: Option<usize>,
}

#[derive(Debug, Clone, Default)]
pub struct FileEntry {
    pub mtime: f64,
    pub symbols: Vec<Symbol>,
    pub calls: Vec<(String, usize)>,
}

#[derive(Debug, Clone, Default)]
pub struct CodeMap {
    pub root: String,
    pub files: BTreeMap<String, FileEntry>,
    pub truncated: bool,
}

const EXCLUDED_DIRS: [&str; 9] = [
    "node_modules", "vendor", "venv", "dist", "build", "target", "__pycache__", "coverage", "out",
];

fn lang_of(path: &str) -> Option<&'static str> {
    let ext = path.rsplit('.').next()?;
    Some(match ext {
        "py" => "python",
        "js" | "jsx" | "mjs" | "cjs" => "js",
        "ts" | "tsx" => "ts",
        "rs" => "rust",
        "go" => "go",
        "java" => "java",
        "scala" | "sc" => "scala",
        "kt" => "kotlin",
        "rb" => "ruby",
        _ => return None,
    })
}

/// Syntax keywords that would otherwise look like calls.
const CALL_STOPWORDS: [&str; 47] = [
    "if", "for", "while", "switch", "catch", "return", "new", "function", "func", "fn", "def",
    "class", "do", "else", "elif", "match", "when", "case", "try", "raise", "throw", "assert",
    "yield", "await", "async", "defer", "select", "loop", "impl", "where", "let", "var", "const",
    "type", "struct", "enum", "trait", "interface", "print", "println", "panic", "sizeof",
    "typeof", "super", "require", "import", "use",
];

/// Python builtins excluded at extraction time (noise removal).
const PY_BUILTINS: [&str; 40] = [
    "print", "len", "range", "int", "str", "float", "bool", "list", "dict", "set", "tuple",
    "open", "sum", "min", "max", "abs", "sorted", "enumerate", "zip", "map", "filter", "isinstance",
    "getattr", "setattr", "hasattr", "type", "super", "repr", "format", "any", "all", "next",
    "iter", "round", "bytes", "frozenset", "reversed", "hash", "id", "vars",
];

// ---------------------------------------------------------------- extraction

fn indent_of(line: &str) -> usize {
    line.len() - line.trim_start().len()
}

fn ident_at(line: &str, from: usize) -> Option<(String, usize)> {
    let b: Vec<char> = line.chars().collect();
    let mut i = from;
    while i < b.len() && b[i].is_whitespace() {
        i += 1;
    }
    let start = i;
    while i < b.len() && (b[i].is_alphanumeric() || b[i] == '_') {
        i += 1;
    }
    (i > start).then(|| (b[start..i].iter().collect(), i))
}

fn strip_kw<'a>(line: &'a str, kws: &[&str]) -> &'a str {
    let mut s = line.trim_start();
    loop {
        let mut hit = false;
        for k in kws {
            if let Some(rest) = s.strip_prefix(k) {
                if rest.starts_with(char::is_whitespace) {
                    s = rest.trim_start();
                    hit = true;
                    break;
                }
            }
        }
        if !hit {
            return s;
        }
    }
}

/// Python extraction. Indentation gives the class/method nesting and the end line
/// of each symbol, which is what `show` needs.
pub fn extract_python(source: &str) -> (Vec<Symbol>, Vec<(String, usize)>) {
    let lines: Vec<&str> = source.split('\n').collect();
    let mut symbols: Vec<Symbol> = Vec::new();
    let mut calls: Vec<(String, usize)> = Vec::new();
    // stack of (indent, name, index into symbols)
    let mut stack: Vec<(usize, String, usize)> = Vec::new();

    for (idx, raw) in lines.iter().enumerate() {
        let lineno = idx + 1;
        let trimmed = raw.trim_start();
        if trimmed.is_empty() {
            continue;
        }
        let ind = indent_of(raw);

        // A line at or left of a symbol's indent ends that symbol's span.
        while let Some(last) = stack.last() {
            let (sind, si) = (last.0, last.2);
            if ind > sind {
                break;
            }
            symbols[si].end = Some(last_nonblank_before(&lines, idx));
            stack.pop();
        }

        let is_class = trimmed.starts_with("class ");
        let after_async = trimmed.strip_prefix("async ").unwrap_or(trimmed);
        let is_def = after_async.starts_with("def ");
        let mut defined: Option<String> = None;

        if is_class || is_def {
            let head = if is_class { &trimmed[6..] } else { &after_async[4..] };
            if let Some((name, _)) = ident_at(head, 0) {
                let parent = stack
                    .iter()
                    .rev()
                    .find(|(_, _, si)| symbols[*si].kind == "class")
                    .map(|(_, n, _)| n.clone());
                let kind = if is_class {
                    "class"
                } else if parent.is_some() {
                    "method"
                } else {
                    "def"
                };
                let sig = if is_class {
                    String::new()
                } else {
                    py_signature(&lines, idx)
                };
                symbols.push(Symbol {
                    kind: kind.to_string(),
                    name: name.clone(),
                    line: lineno,
                    parent,
                    sig,
                    end: None,
                });
                defined = Some(name.clone());
                stack.push((ind, name, symbols.len() - 1));
            }
        }

        if !trimmed.starts_with('#') {
            scan_calls(raw, lineno, &mut calls, true, defined.as_deref());
        }
    }
    let last = lines.len();
    for (_, _, si) in stack {
        symbols[si].end = Some(last_nonblank_before(&lines, last));
    }
    (symbols, calls)
}

fn last_nonblank_before(lines: &[&str], idx: usize) -> usize {
    let mut k = idx;
    while k > 0 && lines[k - 1].trim().is_empty() {
        k -= 1;
    }
    k.max(1)
}

/// `(a, b=1)` with self/cls dropped, joined from the (possibly wrapped) def line.
fn py_signature(lines: &[&str], idx: usize) -> String {
    let mut buf = String::new();
    let mut depth = 0i32;
    for line in lines.iter().skip(idx).take(8) {
        for c in line.chars() {
            if c == '(' {
                depth += 1;
                if depth == 1 {
                    continue;
                }
            }
            if c == ')' {
                depth -= 1;
                if depth == 0 {
                    let args: Vec<String> = split_args(&buf)
                        .into_iter()
                        .filter(|a| {
                            let n = a.split(&[':', '='][..]).next().unwrap_or("").trim();
                            !n.is_empty() && n != "self" && n != "cls" && !n.starts_with('*')
                        })
                        .map(|a| a.split(&[':', '='][..]).next().unwrap_or("").trim().to_string())
                        .collect();
                    return format!("({})", args.join(", "));
                }
            }
            if depth >= 1 {
                buf.push(c);
            }
        }
    }
    String::new()
}

fn split_args(s: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut depth = 0i32;
    let mut cur = String::new();
    for c in s.chars() {
        match c {
            '(' | '[' | '{' => {
                depth += 1;
                cur.push(c);
            }
            ')' | ']' | '}' => {
                depth -= 1;
                cur.push(c);
            }
            ',' if depth == 0 => {
                out.push(cur.trim().to_string());
                cur.clear();
            }
            _ => cur.push(c),
        }
    }
    if !cur.trim().is_empty() {
        out.push(cur.trim().to_string());
    }
    out
}

/// `exclude` is the name defined on this very line — `def f(...)` is a definition,
/// not a call to `f`.
fn scan_calls(
    line: &str,
    lineno: usize,
    calls: &mut Vec<(String, usize)>,
    python: bool,
    exclude: Option<&str>,
) {
    let b: Vec<char> = line.chars().collect();
    let mut i = 0;
    while i < b.len() {
        if b[i].is_alphabetic() || b[i] == '_' {
            let start = i;
            while i < b.len() && (b[i].is_alphanumeric() || b[i] == '_') {
                i += 1;
            }
            let mut j = i;
            while j < b.len() && b[j] == ' ' {
                j += 1;
            }
            if b.get(j) == Some(&'(') {
                let name: String = b[start..i].iter().collect();
                let stop = CALL_STOPWORDS.contains(&name.as_str())
                    || exclude == Some(name.as_str())
                    || (python && PY_BUILTINS.contains(&name.as_str()));
                if !stop {
                    calls.push((name, lineno));
                }
            }
            continue;
        }
        i += 1;
    }
}

fn is_comment_line(line: &str) -> bool {
    let t = line.trim_start();
    t.starts_with("//") || t.starts_with('#') || t.starts_with('*') || t.starts_with("/*")
        || t.starts_with("--") || t.starts_with(';')
}

/// Lightweight per-line extraction for non-Python languages.
pub fn extract_generic(source: &str, lang: &str) -> (Vec<Symbol>, Vec<(String, usize)>) {
    let mut symbols = Vec::new();
    let mut calls = Vec::new();
    for (idx, raw) in source.split('\n').enumerate() {
        let lineno = idx + 1;
        if is_comment_line(raw) {
            continue;
        }
        let defined = match_symbol(raw, lang);
        if let Some((kind, name)) = &defined {
            symbols.push(Symbol {
                kind: kind.clone(),
                name: name.clone(),
                line: lineno,
                parent: None,
                sig: String::new(),
                end: None,
            });
        }
        scan_calls(
            raw,
            lineno,
            &mut calls,
            false,
            defined.as_ref().map(|(_, n)| n.as_str()),
        );
    }
    (symbols, calls)
}

fn match_symbol(line: &str, lang: &str) -> Option<(String, String)> {
    let t = line.trim_start();
    let take = |kind: &str, rest: &str| -> Option<(String, String)> {
        ident_at(rest, 0).map(|(n, _)| (kind.to_string(), n))
    };
    match lang {
        "js" | "ts" => {
            let s = strip_kw(t, &["export", "default", "abstract"]);
            if let Some(r) = s.strip_prefix("class ") {
                return take("class", r);
            }
            if lang == "ts" {
                if let Some(r) = s.strip_prefix("interface ") {
                    return take("interface", r);
                }
                if let Some(r) = s.strip_prefix("type ") {
                    if s.contains('=') {
                        return take("type", r);
                    }
                }
            }
            let s2 = strip_kw(s, &["async"]);
            if let Some(r) = s2.strip_prefix("function") {
                let r = r.trim_start().trim_start_matches('*').trim_start();
                return take("function", r);
            }
            for kw in ["const ", "let ", "var "] {
                if let Some(r) = s.strip_prefix(kw) {
                    if s.contains("=>") {
                        return take("function", r);
                    }
                }
            }
            None
        }
        "rust" => {
            let s = strip_pub(t);
            let s = strip_kw(s, &["async", "unsafe", "const"]);
            for (kw, kind) in [("fn ", "fn"), ("struct ", "struct"), ("enum ", "enum"), ("trait ", "trait")] {
                if let Some(r) = s.strip_prefix(kw) {
                    return take(kind, r);
                }
            }
            if let Some(r) = s.strip_prefix("impl") {
                let r = r.trim_start();
                let r = if r.starts_with('<') {
                    r.split_once('>').map(|(_, b)| b.trim_start()).unwrap_or(r)
                } else {
                    r
                };
                return take("impl", r);
            }
            None
        }
        "go" => {
            if let Some(r) = t.strip_prefix("func ") {
                let r = r.trim_start();
                let r = if r.starts_with('(') {
                    r.split_once(')').map(|(_, b)| b.trim_start()).unwrap_or(r)
                } else {
                    r
                };
                return take("func", r);
            }
            if let Some(r) = t.strip_prefix("type ") {
                return take("type", r);
            }
            None
        }
        "java" => {
            let s = strip_kw(t, &["public", "private", "protected", "static", "final", "abstract"]);
            for (kw, kind) in [("class ", "class"), ("interface ", "interface"), ("enum ", "enum"), ("record ", "record")] {
                if let Some(r) = s.strip_prefix(kw) {
                    return take(kind, r);
                }
            }
            None
        }
        "scala" => {
            let s = strip_kw(t, &["override", "final", "sealed", "abstract", "case", "private", "protected", "implicit"]);
            if let Some(r) = s.strip_prefix("def ") {
                return take("def", r);
            }
            for kw in ["class ", "object ", "trait "] {
                if let Some(r) = s.strip_prefix(kw) {
                    return take("class", r);
                }
            }
            None
        }
        "kotlin" => {
            let s = strip_kw(t, &["override", "private", "protected", "suspend", "inline", "data", "sealed", "abstract", "open"]);
            if let Some(r) = s.strip_prefix("fun ") {
                let r = if r.trim_start().starts_with('<') {
                    r.split_once('>').map(|(_, b)| b.trim_start()).unwrap_or(r)
                } else {
                    r
                };
                return take("fun", r);
            }
            for kw in ["class ", "object ", "interface "] {
                if let Some(r) = s.strip_prefix(kw) {
                    return take("class", r);
                }
            }
            None
        }
        "ruby" => {
            if let Some(r) = t.strip_prefix("def ") {
                let r = r.trim_start().strip_prefix("self.").unwrap_or(r.trim_start());
                return take("def", r);
            }
            for kw in ["class ", "module "] {
                if let Some(r) = t.strip_prefix(kw) {
                    return take("class", r);
                }
            }
            None
        }
        _ => None,
    }
}

fn strip_pub(s: &str) -> &str {
    if let Some(r) = s.strip_prefix("pub") {
        let r = if r.starts_with('(') {
            r.split_once(')').map(|(_, b)| b).unwrap_or(r)
        } else {
            r
        };
        if r.starts_with(char::is_whitespace) {
            return r.trim_start();
        }
    }
    s
}

// ---------------------------------------------------------------- build

fn walk(root: &Path, rel: &str, out: &mut Vec<String>) {
    if out.len() >= MAX_FILES {
        return;
    }
    let dir = if rel.is_empty() { root.to_path_buf() } else { root.join(rel) };
    let mut entries: Vec<_> = match fs::read_dir(&dir) {
        Ok(rd) => rd.filter_map(|e| e.ok()).collect(),
        Err(_) => return,
    };
    entries.sort_by_key(|e| e.file_name());
    for e in entries {
        let name = e.file_name().to_string_lossy().to_string();
        if name.starts_with('.') || EXCLUDED_DIRS.contains(&name.as_str()) {
            continue;
        }
        let child_rel = if rel.is_empty() { name.clone() } else { format!("{}/{}", rel, name) };
        match e.file_type() {
            Ok(ft) if ft.is_dir() => walk(root, &child_rel, out),
            Ok(ft) if ft.is_file() => {
                if name.ends_with(".min.js") || name.ends_with(".min.css") {
                    continue;
                }
                if lang_of(&name).is_some() {
                    out.push(child_rel);
                }
            }
            _ => {}
        }
    }
}

pub fn build_map(root: &Path, old: Option<&CodeMap>) -> CodeMap {
    let root_abs = fs::canonicalize(root).unwrap_or_else(|_| root.to_path_buf());
    let mut rels = Vec::new();
    walk(&root_abs, "", &mut rels);
    let truncated = rels.len() >= MAX_FILES;

    let mut files = BTreeMap::new();
    for rel in rels.into_iter().take(MAX_FILES) {
        let path = root_abs.join(&rel);
        let md = match fs::metadata(&path) {
            Ok(m) => m,
            Err(_) => continue,
        };
        if md.len() > MAX_FILE_SIZE {
            continue;
        }
        let mtime = md
            .modified()
            .ok()
            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        if let Some(prev) = old.and_then(|o| o.files.get(&rel)) {
            if prev.mtime == mtime {
                files.insert(rel, prev.clone());
                continue;
            }
        }
        let source = match fs::read_to_string(&path) {
            Ok(s) => s,
            Err(_) => continue,
        };
        let lang = lang_of(&rel).unwrap_or("python");
        let (symbols, calls) = if lang == "python" {
            extract_python(&source)
        } else {
            extract_generic(&source, lang)
        };
        files.insert(rel, FileEntry { mtime, symbols, calls });
    }
    CodeMap {
        root: root_abs.to_string_lossy().to_string(),
        files,
        truncated,
    }
}

// ---------------------------------------------------------------- query

pub fn project_edges(map: &CodeMap) -> Vec<(String, usize, String)> {
    let defined: BTreeSet<&str> = map
        .files
        .values()
        .flat_map(|f| f.symbols.iter().map(|s| s.name.as_str()))
        .collect();
    let mut edges = Vec::new();
    for (rel, f) in &map.files {
        for (name, line) in &f.calls {
            if defined.contains(name.as_str()) {
                edges.push((rel.clone(), *line, name.clone()));
            }
        }
    }
    edges
}

pub fn render_outline(map: &CodeMap, rel: &str) -> String {
    let f = match map.files.get(rel) {
        Some(f) => f,
        None => {
            return format!(
                "{}: not indexed (path must be repo-relative; see `stats` for scope)",
                rel
            )
        }
    };
    let mut out = vec![format!("{} — {} symbols", rel, f.symbols.len())];
    for s in &f.symbols {
        let indent = if s.parent.is_some() { "  " } else { "" };
        // A signature already names the symbol; the kind label adds nothing then.
        let label = if s.sig.is_empty() {
            format!("{} {}", s.kind, s.name)
        } else {
            format!("{}{}", s.name, s.sig)
        };
        out.push(format!("{} {}{}", s.line, indent, label));
    }
    out.join("\n")
}

/// One line per file, public symbols first, grouped under directory headers.
pub fn render_overview(map: &CodeMap, per_file: usize) -> String {
    let mut out = vec![format!(
        "{} files — drill: outline <dir/file> | doc|show <symbol>",
        map.files.len()
    )];
    let mut last_dir: Option<String> = None;
    for (rel, f) in &map.files {
        let tops: Vec<&Symbol> = f.symbols.iter().filter(|s| s.parent.is_none()).collect();
        if tops.is_empty() {
            continue;
        }
        let (dir, base) = match rel.rsplit_once('/') {
            Some((d, b)) => (d.to_string(), b.to_string()),
            None => (String::new(), rel.clone()),
        };
        if last_dir.as_deref() != Some(dir.as_str()) {
            if !dir.is_empty() {
                out.push(format!("{}/", dir));
            }
            last_dir = Some(dir.clone());
        }
        let mut ordered: Vec<&&Symbol> = tops.iter().collect();
        ordered.sort_by_key(|s| s.name.starts_with('_'));
        let names: Vec<&str> = ordered.iter().take(per_file).map(|s| s.name.as_str()).collect();
        let extra = if tops.len() > per_file {
            format!(" (+{} more)", tops.len() - per_file)
        } else {
            String::new()
        };
        let indent = if dir.is_empty() { "" } else { "  " };
        out.push(format!("{}{}: {}{}", indent, base, names.join(" "), extra));
    }
    out.join("\n")
}

pub fn find_symbol(map: &CodeMap, query: &str, limit: usize) -> Vec<(String, usize, String, String)> {
    let q = query.to_lowercase();
    let mut exact = Vec::new();
    let mut sub = Vec::new();
    for (rel, f) in &map.files {
        for s in &f.symbols {
            let row = (rel.clone(), s.line, s.kind.clone(), s.name.clone());
            if s.name == query {
                exact.push(row);
            } else if s.name.to_lowercase().contains(&q) {
                sub.push(row);
            }
        }
    }
    let src = if exact.is_empty() { sub } else { exact };
    src.into_iter().take(limit).collect()
}

pub fn find_callers(map: &CodeMap, name: &str, limit: usize) -> Vec<(String, usize)> {
    project_edges(map)
        .into_iter()
        .filter(|(_, _, callee)| callee == name)
        .map(|(rel, line, _)| (rel, line))
        .take(limit)
        .collect()
}

fn locate<'a>(map: &'a CodeMap, name: &str) -> Vec<(&'a String, &'a Symbol)> {
    map.files
        .iter()
        .flat_map(|(rel, f)| f.symbols.iter().filter(|s| s.name == name).map(move |s| (rel, s)))
        .collect()
}

fn span(map: &CodeMap, rel: &str, sym: &Symbol) -> usize {
    if let Some(e) = sym.end {
        return e;
    }
    let following: Vec<usize> = map.files[rel]
        .symbols
        .iter()
        .filter(|s| s.line > sym.line)
        .map(|s| s.line)
        .collect();
    following.into_iter().min().map(|n| n - 1).unwrap_or(sym.line + 40)
}

/// Fold a long docstring to its first line + a `doc` pointer. `show` is the code
/// view; the full prose is one `doc <name>` away, so nothing is stranded.
fn fold_docstring(body: Vec<String>, name: &str) -> Vec<String> {
    let sig_end = body.iter().take(6).position(|l| l.trim_end().ends_with(':'));
    let sig_end = match sig_end {
        Some(i) if i + 1 < body.len() => i,
        _ => return body,
    };
    let first_raw = &body[sig_end + 1];
    let first = first_raw.trim_start();
    let q = if first.starts_with("\"\"\"") {
        "\"\"\""
    } else if first.starts_with("'''") {
        "'''"
    } else {
        return body;
    };
    if first.len() > 3 && first.trim_end().ends_with(q) {
        return body; // one-liner: keep
    }
    let close = body
        .iter()
        .enumerate()
        .skip(sig_end + 2)
        .find(|(_, l)| l.contains(q))
        .map(|(i, _)| i);
    let close = match close {
        Some(c) if c - sig_end > 2 => c,
        _ => return body, // short docstring: keep
    };
    let indent = &first_raw[..first_raw.len() - first.len()];
    let summary = first[3..].trim();
    let summary = if summary.is_empty() { "…" } else { summary };
    let folded = format!(
        "{}\"\"\"{} … (+{} doc lines: `doc {}`)\"\"\"",
        indent,
        summary,
        close - sig_end - 1,
        name
    );
    let mut out: Vec<String> = body[..sig_end + 1].to_vec();
    out.push(folded);
    out.extend_from_slice(&body[close + 1..]);
    out
}

pub fn symbol_body(map: &CodeMap, root: &Path, name: &str) -> String {
    let hits = locate(map, name);
    if hits.is_empty() {
        return format!("no symbol named '{}' (try `find` for substring matches)", name);
    }
    let (rel, sym) = hits[0];
    let start = sym.line;
    let end = span(map, rel, sym);
    let source = match fs::read_to_string(root.join(rel)) {
        Ok(s) => s,
        Err(_) => return format!("{}:{} (file unreadable — Read it instead)", rel, start),
    };
    let lines: Vec<&str> = source.split('\n').collect();
    let end = end.min(lines.len());
    let mut body: Vec<String> = lines[start - 1..end].iter().map(|s| s.to_string()).collect();
    if rel.ends_with(".py") {
        body = fold_docstring(body, name);
    }
    let extra = if hits.len() > 1 {
        format!(" (+{} more definitions: `find {}`)", hits.len() - 1, name)
    } else {
        String::new()
    };
    format!("{}:{}-{}{}\n{}", rel, start, end, extra, body.join("\n"))
}

/// Signature + docstring only — the understanding-phase view.
pub fn symbol_doc(map: &CodeMap, root: &Path, name: &str) -> String {
    let hits = locate(map, name);
    if hits.is_empty() {
        return format!("no symbol named '{}' (try `find` for substring matches)", name);
    }
    let (rel, sym) = hits[0];
    let start = sym.line;
    let end = sym.end.unwrap_or(start);
    let source = match fs::read_to_string(root.join(rel)) {
        Ok(s) => s,
        Err(_) => return format!("{}:{} (file unreadable — Read it instead)", rel, start),
    };
    let lines: Vec<&str> = source.split('\n').collect();
    let mut sig_lines = Vec::new();
    for n in start..(start + 5).min(lines.len() + 1) {
        let l = lines[n - 1];
        sig_lines.push(l.to_string());
        if l.trim_end().ends_with(':') || l.trim_end().ends_with('{') {
            break;
        }
    }
    let head = format!("{}:{}-{}\n{}", rel, start, end, sig_lines.join("\n"));
    if let Some(doc) = python_docstring(&lines, start + sig_lines.len() - 1) {
        format!("{}\n\"\"\"{}\"\"\"", head, doc)
    } else {
        format!("{}\n(no docstring — `show {}` for the body)", head, name)
    }
}

fn python_docstring(lines: &[&str], after_sig: usize) -> Option<String> {
    let first_raw = lines.get(after_sig)?;
    let first = first_raw.trim_start();
    let q = if first.starts_with("\"\"\"") {
        "\"\"\""
    } else if first.starts_with("'''") {
        "'''"
    } else {
        return None;
    };
    let rest = &first[3..];
    if let Some(endq) = rest.find(q) {
        return Some(rest[..endq].trim().to_string());
    }
    let mut buf = vec![rest.trim().to_string()];
    for l in lines.iter().skip(after_sig + 1) {
        if let Some(endq) = l.find(q) {
            let tail = l[..endq].trim();
            if !tail.is_empty() {
                buf.push(tail.to_string());
            }
            return Some(buf.join("\n").trim().to_string());
        }
        buf.push(l.trim().to_string());
    }
    None
}

pub struct Stats {
    pub files: usize,
    pub symbols: usize,
    pub edges: usize,
    pub truncated: bool,
}

pub fn map_stats(map: &CodeMap) -> Stats {
    Stats {
        files: map.files.len(),
        symbols: map.files.values().map(|f| f.symbols.len()).sum(),
        edges: project_edges(map).len(),
        truncated: map.truncated,
    }
}

// ---------------------------------------------------------------- cache

pub fn cache_path(root: &Path) -> PathBuf {
    let abs = fs::canonicalize(root).unwrap_or_else(|_| root.to_path_buf());
    let digest = crate::rewrite::digest(&abs.to_string_lossy());
    runtime_base_dir().join("codemap").join(format!("{}.json", &digest[..12]))
}

pub fn to_json(map: &CodeMap) -> Json {
    let files = map
        .files
        .iter()
        .map(|(rel, f)| {
            let symbols = Json::Arr(
                f.symbols
                    .iter()
                    .map(|s| {
                        Json::Arr(vec![
                            Json::s(s.kind.clone()),
                            Json::s(s.name.clone()),
                            Json::Num(s.line as f64),
                            match &s.parent {
                                Some(p) => Json::s(p.clone()),
                                None => Json::Null,
                            },
                            Json::s(s.sig.clone()),
                            match s.end {
                                Some(e) => Json::Num(e as f64),
                                None => Json::Null,
                            },
                        ])
                    })
                    .collect(),
            );
            let calls = Json::Arr(
                f.calls
                    .iter()
                    .map(|(n, l)| Json::Arr(vec![Json::s(n.clone()), Json::Num(*l as f64)]))
                    .collect(),
            );
            (
                rel.clone(),
                Json::obj(vec![
                    ("mtime", Json::Num(f.mtime)),
                    ("symbols", symbols),
                    ("calls", calls),
                ]),
            )
        })
        .collect();
    Json::obj(vec![
        ("version", Json::Num(MAP_VERSION as f64)),
        ("root", Json::s(map.root.clone())),
        ("files", Json::Obj(files)),
        ("truncated", Json::Bool(map.truncated)),
    ])
}

pub fn from_json(v: &Json) -> Option<CodeMap> {
    if v.get("version").and_then(|x| x.as_f64())? as i64 != MAP_VERSION {
        return None;
    }
    let files_obj = v.get("files")?.as_obj()?;
    let mut files = BTreeMap::new();
    for (rel, fv) in files_obj {
        let mtime = fv.get("mtime").and_then(|x| x.as_f64()).unwrap_or(0.0);
        let mut symbols = Vec::new();
        if let Some(arr) = fv.get("symbols").and_then(|x| x.as_arr()) {
            for s in arr {
                let a = match s.as_arr() {
                    Some(a) if a.len() >= 6 => a,
                    _ => continue,
                };
                symbols.push(Symbol {
                    kind: a[0].as_str().unwrap_or("").to_string(),
                    name: a[1].as_str().unwrap_or("").to_string(),
                    line: a[2].as_f64().unwrap_or(0.0) as usize,
                    parent: a[3].as_str().map(|s| s.to_string()),
                    sig: a[4].as_str().unwrap_or("").to_string(),
                    end: a[5].as_f64().map(|n| n as usize),
                });
            }
        }
        let mut calls = Vec::new();
        if let Some(arr) = fv.get("calls").and_then(|x| x.as_arr()) {
            for c in arr {
                if let Some(a) = c.as_arr() {
                    if a.len() >= 2 {
                        calls.push((
                            a[0].as_str().unwrap_or("").to_string(),
                            a[1].as_f64().unwrap_or(0.0) as usize,
                        ));
                    }
                }
            }
        }
        files.insert(rel.clone(), FileEntry { mtime, symbols, calls });
    }
    Some(CodeMap {
        root: v.get("root").and_then(|x| x.as_str()).unwrap_or("").to_string(),
        files,
        truncated: v.get("truncated").and_then(|x| x.as_bool()).unwrap_or(false),
    })
}

pub fn load_map(path: &Path) -> Option<CodeMap> {
    let text = fs::read_to_string(path).ok()?;
    from_json(&crate::json::parse(&text)?)
}

pub fn save_map(path: &Path, map: &CodeMap) -> bool {
    let parent = match path.parent() {
        Some(p) => p,
        None => return false,
    };
    if fs::create_dir_all(parent).is_err() {
        return false;
    }
    let tmp = parent.join(format!("map.tmp.{}", std::process::id()));
    if fs::write(&tmp, to_json(map).dump()).is_err() {
        return false;
    }
    fs::rename(&tmp, path).is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    const PY: &str = "\
import os

def helper(a, b=1):
    return a + b

class Greeter:
    def greet(self, name):
        print(helper(1, 2))
        return os.path.join(\"hi\", name)

async def fetch_all():
    return helper(3)
";

    #[test]
    fn python_symbols_kinds_parents_and_spans() {
        let (syms, _) = extract_python(PY);
        let names: Vec<&str> = syms.iter().map(|s| s.name.as_str()).collect();
        assert_eq!(names, vec!["helper", "Greeter", "greet", "fetch_all"]);
        let greet = syms.iter().find(|s| s.name == "greet").unwrap();
        assert_eq!(greet.kind, "method");
        assert_eq!(greet.parent.as_deref(), Some("Greeter"));
        let helper = syms.iter().find(|s| s.name == "helper").unwrap();
        assert_eq!(helper.line, 3);
        assert_eq!(helper.end, Some(4));
        assert_eq!(helper.sig, "(a, b)");
    }

    #[test]
    fn python_calls_exclude_builtins() {
        let (_, calls) = extract_python(PY);
        let names: Vec<&str> = calls.iter().map(|(n, _)| n.as_str()).collect();
        assert!(names.contains(&"helper"));
        assert!(!names.contains(&"print"));
    }

    #[test]
    fn generic_extraction_across_languages() {
        let (ts, _) = extract_generic(
            "export function loadUser(id: string) {}\nconst saveUser = async (u) => {}\nexport class UserStore {}\ninterface User {}",
            "ts",
        );
        let names: Vec<&str> = ts.iter().map(|s| s.name.as_str()).collect();
        assert!(names.contains(&"loadUser"));
        assert!(names.contains(&"saveUser"));
        assert!(names.contains(&"UserStore"));
        assert!(names.contains(&"User"));

        let (rs, _) = extract_generic(
            "pub fn parse_all(input: &str) -> Vec<Node> {}\nstruct Node {}\npub trait Visitor {}\nimpl Node {}",
            "rust",
        );
        let names: Vec<&str> = rs.iter().map(|s| s.name.as_str()).collect();
        assert!(names.contains(&"parse_all"));
        assert!(names.contains(&"Node"));
        assert!(names.contains(&"Visitor"));

        let (go, _) = extract_generic("func Load(id string) error { return nil }\nfunc (s *Store) Save() {}\ntype Store struct{}", "go");
        let names: Vec<&str> = go.iter().map(|s| s.name.as_str()).collect();
        assert!(names.contains(&"Load"));
        assert!(names.contains(&"Save"));
        assert!(names.contains(&"Store"));
    }

    #[test]
    fn generic_skips_comment_lines() {
        let (syms, calls) = extract_generic("// function ghost() {}\nfunction real() {}", "js");
        assert_eq!(syms.len(), 1);
        assert_eq!(syms[0].name, "real");
        assert!(!calls.iter().any(|(n, _)| n == "ghost"));
    }

    fn tmpdir(tag: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("ts-cm-test-{}-{}", tag, std::process::id()));
        let _ = fs::remove_dir_all(&d);
        fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn build_walks_excludes_and_is_incremental() {
        let d = tmpdir("build");
        fs::create_dir_all(d.join("src")).unwrap();
        fs::create_dir_all(d.join("node_modules")).unwrap();
        fs::write(d.join("src/app.py"), PY).unwrap();
        fs::write(d.join("node_modules/lib.js"), "function x() {}").unwrap();
        fs::write(d.join("notes.txt"), "not code").unwrap();
        let m = build_map(&d, None);
        assert!(m.files.contains_key("src/app.py"));
        assert!(!m.files.keys().any(|k| k.contains("node_modules")));
        assert!(!m.files.contains_key("notes.txt"));

        let m2 = build_map(&d, Some(&m));
        assert_eq!(m2.files["src/app.py"].symbols.len(), m.files["src/app.py"].symbols.len());
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn queries_return_pointers_and_bodies() {
        let d = tmpdir("query");
        fs::create_dir_all(d.join("src")).unwrap();
        fs::write(d.join("src/app.py"), PY).unwrap();
        let m = build_map(&d, None);

        let out = render_outline(&m, "src/app.py");
        assert!(out.contains("helper(a, b)"));
        assert!(out.contains("class Greeter"));
        assert!(!out.contains("def helper")); // the signature already names it

        let ov = render_overview(&m, 4);
        assert!(ov.contains("app.py"));
        assert!(ov.contains("helper"));
        assert!(!ov.contains("greet")); // methods stay below overview granularity

        let body = symbol_body(&m, &d, "helper");
        assert!(body.starts_with("src/app.py:3-"));
        assert!(body.contains("return a + b"));
        assert!(!body.contains("class Greeter"));

        assert!(symbol_body(&m, &d, "nope").contains("no symbol"));
        assert_eq!(find_symbol(&m, "helper", 10).len(), 1);
        assert_eq!(find_callers(&m, "helper", 10).len(), 2);
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn doc_returns_signature_and_docstring_only() {
        let d = tmpdir("doc");
        fs::write(
            d.join("m.py"),
            "def build_thing(a, b=2):\n    \"\"\"Build the thing.\n\n    Slowly.\"\"\"\n    return a + b\n",
        )
        .unwrap();
        let m = build_map(&d, None);
        let out = symbol_doc(&m, &d, "build_thing");
        assert!(out.contains("def build_thing(a, b=2):"));
        assert!(out.contains("Build the thing."));
        assert!(!out.contains("return a + b"));
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn show_folds_long_docstrings_but_keeps_short_ones() {
        let d = tmpdir("fold");
        fs::write(
            d.join("m.py"),
            "def busy(a):\n    \"\"\"First line.\n\n    Second paragraph.\n    More prose.\n    \"\"\"\n    return a * 2\n\ndef tiny(a):\n    \"\"\"One liner.\"\"\"\n    return a\n",
        )
        .unwrap();
        let m = build_map(&d, None);
        let busy = symbol_body(&m, &d, "busy");
        assert!(busy.contains("First line."));
        assert!(!busy.contains("Second paragraph."));
        assert!(busy.contains("doc busy"));
        assert!(busy.contains("return a * 2"));
        let tiny = symbol_body(&m, &d, "tiny");
        assert!(tiny.contains("\"\"\"One liner.\"\"\""));
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn cache_roundtrips_and_rejects_stale_versions() {
        let d = tmpdir("cache");
        fs::write(d.join("a.py"), PY).unwrap();
        let m = build_map(&d, None);
        let p = d.join("map.json");
        assert!(save_map(&p, &m));
        let back = load_map(&p).unwrap();
        assert_eq!(back.files.len(), m.files.len());
        assert_eq!(back.files["a.py"].symbols[0].name, "helper");

        let mut v = to_json(&m);
        if let Json::Obj(ref mut map) = v {
            map.insert("version".into(), Json::Num(1.0));
        }
        fs::write(&p, v.dump()).unwrap();
        assert!(load_map(&p).is_none());
        let _ = fs::remove_dir_all(&d);
    }

    #[test]
    fn edges_keep_only_project_internal_names() {
        let d = tmpdir("edges");
        fs::write(d.join("a.py"), "def f():\n    return g()\n").unwrap();
        fs::write(d.join("b.py"), "def g():\n    return requests.get('x')\n").unwrap();
        let m = build_map(&d, None);
        let edges = project_edges(&m);
        assert!(edges.iter().any(|(_, _, n)| n == "g"));
        assert!(!edges.iter().any(|(_, _, n)| n == "get"));
        let _ = fs::remove_dir_all(&d);
    }
}
