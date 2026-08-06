//! Entry layer: one binary, one subcommand per hook event plus the CLIs.
//!
//! Every path is fail-open — on any unexpected condition we print nothing and
//! exit 0, which Claude Code reads as "allow, unchanged".

use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use token_saver::audit;
use token_saver::codemap as cm;
use token_saver::guard::{self, Decision, ReadInput};
use token_saver::json::{parse, Json};
use token_saver::rewrite as rw;
use token_saver::state::{self, State};

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let cmd = args.first().map(|s| s.as_str()).unwrap_or("");
    let rest = &args[args.len().min(1)..];

    let result = std::panic::catch_unwind(|| match cmd {
        "guard" => hook_guard(),
        "post-tool" => hook_post_tool(),
        "session-start" => hook_session_start(),
        "context-probe" => hook_context_probe(),
        "codemap" => cli_codemap(rest),
        "guardctl" => cli_guardctl(rest),
        "audit" => cli_audit(rest),
        "version" | "--version" | "-V" => {
            println!("token-saver {}", env!("CARGO_PKG_VERSION"));
        }
        _ => {
            eprintln!(
                "usage: token-saver <guard|post-tool|session-start|context-probe|codemap|guardctl|audit|version>"
            );
        }
    });
    // fail-open: never surface a crash to the session
    let _ = result;
    ExitCode::SUCCESS
}

fn read_stdin() -> Option<Json> {
    let mut buf = String::new();
    std::io::stdin().read_to_string(&mut buf).ok()?;
    parse(&buf)
}

fn emit(v: Json) {
    let mut out = std::io::stdout();
    let _ = writeln!(out, "{}", v.dump());
    let _ = out.flush();
}

fn globally_disabled() -> bool {
    state::runtime_base_dir().join("disabled").exists()
}

fn log_dir() -> PathBuf {
    state::runtime_base_dir().join("logs")
}

fn resolve(path: &str, cwd: &str) -> String {
    let p = Path::new(path);
    if p.is_absolute() {
        return path.to_string();
    }
    Path::new(cwd).join(p).to_string_lossy().to_string()
}

fn codemap_cmd() -> String {
    let exe = std::env::current_exe()
        .map(|p| p.to_string_lossy().to_string())
        .unwrap_or_else(|_| "token-saver".to_string());
    format!("{} codemap", exe)
}

// ---------------------------------------------------------------- PreToolUse

fn hook_guard() {
    let data = match read_stdin() {
        Some(d) => d,
        None => return,
    };
    if globally_disabled() {
        return;
    }
    let tool = data.get("tool_name").and_then(|v| v.as_str()).unwrap_or("");
    let cwd = data.get("cwd").and_then(|v| v.as_str()).unwrap_or(".").to_string();
    let sp = state::state_path(data.get("session_id").and_then(|v| v.as_str()).unwrap_or(""));
    let mut st = state::load_state(&sp);

    let cwd_for_stat = cwd.clone();
    let stat = move |p: &str| state::stat_file(Path::new(&resolve(p, &cwd_for_stat)));

    let decision = match tool {
        "Bash" => {
            let command = data.str_at("tool_input", "command").unwrap_or("");
            let root = PathBuf::from(&cwd);
            let resolver = |name: &str| -> Option<String> {
                // load only — guards must stay instant; no cache -> allow
                let map = cm::load_map(&cm::cache_path(&root))?;
                for (rel, f) in &map.files {
                    if f.symbols.iter().any(|s| s.name == name) {
                        return Some(Path::new(&map.root).join(rel).to_string_lossy().to_string());
                    }
                }
                None
            };
            guard::check_bash(command, &mut st, &stat, Some(&resolver))
        }
        "Read" => {
            let ti = data.get("tool_input");
            let path = data.str_at("tool_input", "file_path").unwrap_or("");
            let bounded = ti
                .map(|t| t.get("limit").is_some() || t.get("offset").is_some())
                .unwrap_or(false);
            let abs = resolve(path, &cwd);
            let cmd = codemap_cmd();
            guard::check_read(
                &ReadInput { path: &abs, bounded },
                &mut st,
                &stat,
                Some(&cmd),
            )
        }
        "Grep" => {
            let pattern = data.str_at("tool_input", "pattern").unwrap_or("");
            let mode = data.str_at("tool_input", "output_mode");
            let head = data
                .get("tool_input")
                .map(|t| t.get("head_limit").is_some())
                .unwrap_or(false);
            guard::check_grep(pattern, mode, head, &mut st)
        }
        "Write" => {
            let path = data.str_at("tool_input", "file_path").unwrap_or("");
            guard::check_write(&resolve(path, &cwd), &mut st, &stat)
        }
        _ => return,
    };

    let saved = state::save_state(&sp, &st);
    if let Decision::Deny(reason) = &decision {
        // Emitting deny-once where state cannot be saved would deny every time.
        if !saved && reason.ends_with(guard::RETRY_HINT) {
            return;
        }
        emit(Json::obj(vec![(
            "hookSpecificOutput",
            Json::obj(vec![
                ("hookEventName", Json::s("PreToolUse")),
                ("permissionDecision", Json::s("deny")),
                (
                    "permissionDecisionReason",
                    Json::s(format!("[token-saver] {}", reason)),
                ),
            ]),
        )]));
    }
}

// ---------------------------------------------------------------- PostToolUse

fn output_text(data: &Json) -> Option<(String, bool)> {
    let out = data.get("tool_output").or_else(|| data.get("tool_response"))?;
    match out {
        Json::Str(s) => Some((s.clone(), false)),
        Json::Obj(_) => out.get("content").and_then(|c| c.as_str()).map(|s| (s.to_string(), true)),
        _ => None,
    }
}

fn rebuild(data: &Json, new_text: String, was_obj: bool) -> Json {
    if !was_obj {
        return Json::Str(new_text);
    }
    let out = data.get("tool_output").or_else(|| data.get("tool_response"));
    match out {
        Some(Json::Obj(m)) => {
            let mut m2 = m.clone();
            m2.insert("content".into(), Json::Str(new_text));
            Json::Obj(m2)
        }
        _ => Json::Str(new_text),
    }
}

fn hook_post_tool() {
    let data = match read_stdin() {
        Some(d) => d,
        None => return,
    };
    if globally_disabled() {
        return;
    }
    let tool = data.get("tool_name").and_then(|v| v.as_str()).unwrap_or("");
    let cwd = data.get("cwd").and_then(|v| v.as_str()).unwrap_or(".").to_string();
    let session = data.get("session_id").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let sp = state::state_path(&session);

    if tool == "Read" || tool == "Edit" {
        let path = resolve(data.str_at("tool_input", "file_path").unwrap_or(""), &cwd);
        let (exists, _, mtime, _) = state::stat_file(Path::new(&path));
        if exists {
            let mut st = state::load_state(&sp);
            if tool == "Read" {
                let full = data
                    .get("tool_input")
                    .map(|t| t.get("offset").is_none() && t.get("limit").is_none())
                    .unwrap_or(true);
                st.reads.insert(path, (mtime, full));
            } else {
                st.edits.insert(path, mtime);
            }
            state::save_state(&sp, &st);
        }
        return;
    }
    if !matches!(tool, "Bash" | "Grep" | "Glob") {
        return;
    }
    let (text, was_obj) = match output_text(&data) {
        Some(t) => t,
        None => return,
    };
    let mut st = state::load_state(&sp);
    let final_text: String;

    if tool == "Bash" {
        let raw = data.get("tool_output").or_else(|| data.get("tool_response"));
        // Unknown shape counts as an error: keep the generous limits when in doubt.
        let is_err = raw
            .and_then(|r| r.get("isError"))
            .and_then(|v| v.as_bool())
            .unwrap_or(true);
        let (trigger, head, tail) = if is_err {
            (rw::TRUNC_TRIGGER, rw::TRUNC_HEAD, rw::TRUNC_TAIL)
        } else {
            (rw::TRUNC_TRIGGER_OK, rw::TRUNC_HEAD_OK, rw::TRUNC_TAIL_OK)
        };
        let digest = rw::digest(&text.chars().take(4096).collect::<String>());
        let sess = session.chars().take(8).collect::<String>();
        let sess = if sess.is_empty() { "sess".to_string() } else { sess };
        let log_path = log_dir().join(format!("{}-{}.log", sess, &digest[..10]));
        let log_str = log_path.to_string_lossy().to_string();
        let mut stashed = false;
        let stash = |stashed: &mut bool| {
            if !*stashed {
                let _ = std::fs::create_dir_all(log_dir());
                let _ = std::fs::write(&log_path, &text);
                *stashed = true;
            }
        };

        let (cleaned, _) = rw::clean_output(&text);
        let mut cur = cleaned;

        // Success: fold all recognized progress lines. Failure: fold only the
        // provably-non-diagnostic ones (tracebacks stay intact).
        let (collapsed, n) = rw::collapse_progress(&cur, &log_str, is_err);
        if n > 0 {
            stash(&mut stashed);
            cur = collapsed;
        }
        if is_err {
            let (folded, n2) = rw::fold_tracebacks(&cur, &log_str);
            if n2 > 0 {
                stash(&mut stashed);
                cur = folded;
            }
        }

        let command = data.str_at("tool_input", "command").unwrap_or("");
        let cmd_key = rw::digest(command.trim());
        let prev_out = st.bash_out.get(&cmd_key).cloned();
        let (dedup, out_key) = rw::dedup_output(&cur, prev_out.as_deref());
        st.remember_output(&cmd_key, &out_key, 50);

        if let Some(repl) = dedup {
            cur = repl;
        } else {
            let prev_text = st.bash_prev.get(&cmd_key).cloned();
            let drift = rw::delta_output(&cur, prev_text.as_deref());
            st.remember_text(&cmd_key, &cur, rw::DELTA_KEEP, rw::DELTA_MAX_STORE);
            match drift {
                Some(d) => {
                    stash(&mut stashed); // unchanged bulk recoverable from the log
                    cur = d;
                }
                None => {
                    if cur.len() > trigger {
                        stash(&mut stashed);
                        let capped = if !is_err && rw::looks_like_diff(&cur) {
                            let (c, n) = rw::cap_diff(
                                &cur,
                                &log_str,
                                rw::DIFF_FULL_CHARS,
                                rw::DIFF_POINTER_CHARS,
                            );
                            (n > 0 || c != cur).then_some(c)
                        } else {
                            None
                        };
                        cur = match capped {
                            Some(c) => c,
                            None => rw::truncate_output(&cur, &log_str, trigger, head, tail).0,
                        };
                    }
                }
            }
        }
        final_text = cur;
    } else if tool == "Grep" {
        final_text = rw::cap_grep(&text, rw::GREP_FULL_LINES, rw::GREP_POINTER_CHARS).0;
    } else {
        final_text = rw::cap_lines(&text, rw::CAP_GLOB_LINES).0;
    }

    if final_text == text {
        state::save_state(&sp, &st); // keep the dedup/delta records
        return;
    }
    st.add_saved(text.len() as i64 - final_text.len() as i64);
    state::save_state(&sp, &st);
    emit(Json::obj(vec![(
        "hookSpecificOutput",
        Json::obj(vec![
            ("hookEventName", Json::s("PostToolUse")),
            ("updatedToolOutput", rebuild(&data, final_text, was_obj)),
        ]),
    )]));
}

// ---------------------------------------------------------------- SessionStart

fn creed() -> String {
    format!(
        "[token-saver] Frugal-context rules (hooks enforce these; deny reasons show the fix):\n\
- Understand the repo top-down: `{cm} overview` once, then\n\
  find|callers|outline <arg> for structure, `doc <symbol>` for what something does,\n\
  `show <symbol>` only for the body you are about to change — never whole-file Reads.\n\
- Locate before reading: Grep/Glob or codemap first, then Read slices (offset/limit) of big files.\n\
- Never re-read unchanged files. Never cat lockfiles/minified/vendored code.\n\
- Long commands: append `2>&1 | tail -40`. Oversized outputs are auto-truncated; full log path is shown in the result.\n\
- Broad exploration / big-file digestion -> delegate to token-saver:scout / token-saver:digest subagents; keep raw dumps out of this context.\n\
- Modify with Edit, not Write: Write re-emits the whole file (output tokens ~5x input price).\n\
- Keep replies lean; never echo file contents back.\n\
- /token-saver:token-audit = where tokens went. /token-saver:token-diet on|off|status = guard control.",
        cm = codemap_cmd()
    )
}

fn hook_session_start() {
    let data = match read_stdin() {
        Some(d) => d,
        None => return,
    };
    let source = data.get("source").and_then(|v| v.as_str()).unwrap_or("startup");
    let sp = state::state_path(data.get("session_id").and_then(|v| v.as_str()).unwrap_or(""));

    if source == "clear" {
        state::save_state(&sp, &State::default());
    } else if source == "compact" {
        let mut st = state::load_state(&sp);
        st.reset_context_memory();
        state::save_state(&sp, &st);
    }
    if globally_disabled() {
        return;
    }
    if matches!(source, "startup" | "clear" | "compact") {
        emit(Json::obj(vec![(
            "hookSpecificOutput",
            Json::obj(vec![
                ("hookEventName", Json::s("SessionStart")),
                ("additionalContext", Json::s(creed())),
            ]),
        )]));
    }
}

// ---------------------------------------------------------------- UserPromptSubmit

fn hook_context_probe() {
    let data = match read_stdin() {
        Some(d) => d,
        None => return,
    };
    if globally_disabled() {
        return;
    }
    let transcript = match data.get("transcript_path").and_then(|v| v.as_str()) {
        Some(p) => p,
        None => return,
    };
    let tokens = match context_tokens(Path::new(transcript)) {
        Some(t) => t,
        None => return,
    };
    let sp = state::state_path(data.get("session_id").and_then(|v| v.as_str()).unwrap_or(""));
    let mut st = state::load_state(&sp);
    if let Some(threshold) = guard::pick_nudge(tokens, &mut st) {
        state::save_state(&sp, &st);
        let msg = format!(
            "[token-saver] Context ~{}k tokens (crossed {}k). Wrap up open threads, prefer /compact \
at the next natural break, avoid new full-file reads, delegate sweeps to scout.",
            tokens / 1000,
            threshold / 1000
        );
        emit(Json::obj(vec![(
            "hookSpecificOutput",
            Json::obj(vec![
                ("hookEventName", Json::s("UserPromptSubmit")),
                ("additionalContext", Json::s(msg)),
            ]),
        )]));
    }
}

/// input_tokens + cache_read + cache_creation of the last assistant message.
fn context_tokens(transcript: &Path) -> Option<i64> {
    let text = std::fs::read_to_string(transcript).ok()?;
    for line in text.lines().rev().take(400) {
        let v = match parse(line) {
            Some(v) => v,
            None => continue,
        };
        let usage = match v.get("message").and_then(|m| m.get("usage")) {
            Some(u) => u,
            None => continue,
        };
        if usage.get("input_tokens").is_some() {
            let g = |k: &str| usage.get(k).and_then(|x| x.as_f64()).unwrap_or(0.0);
            return Some((g("input_tokens") + g("cache_read_input_tokens") + g("cache_creation_input_tokens")) as i64);
        }
    }
    None
}

// ---------------------------------------------------------------- CLIs

fn cli_codemap(args: &[String]) {
    let mut sub = "";
    let mut arg: Option<&str> = None;
    let mut root = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--root" => {
                if let Some(v) = args.get(i + 1) {
                    root = PathBuf::from(v);
                    i += 1;
                }
            }
            s if sub.is_empty() => sub = s,
            s if arg.is_none() => arg = Some(s),
            _ => {}
        }
        i += 1;
    }
    if sub.is_empty() {
        println!("usage: token-saver codemap <overview|outline|find|doc|show|callers|stats> [arg] [--root DIR]");
        return;
    }
    let cpath = cm::cache_path(&root);
    let map = cm::build_map(&root, cm::load_map(&cpath).as_ref());
    cm::save_map(&cpath, &map);

    match sub {
        "build" | "stats" => {
            let s = cm::map_stats(&map);
            let extra = if s.truncated { " (TRUNCATED: narrow --root)" } else { "" };
            println!("files={} symbols={} edges={}{}", s.files, s.symbols, s.edges, extra);
        }
        "overview" => println!("{}", cm::render_overview(&map, cm::OVERVIEW_PER_FILE)),
        "outline" => match arg {
            Some(a) => {
                let rel = rel_to(a, &root);
                println!("{}", cm::render_outline(&map, &rel));
            }
            None => println!("outline needs a file path"),
        },
        "find" => match arg {
            Some(a) => {
                let rows = cm::find_symbol(&map, a, 50);
                if rows.is_empty() {
                    println!("no symbol matching '{}'", a);
                } else {
                    for (rel, line, kind, name) in rows {
                        println!("{}:{} {} {}", rel, line, kind, name);
                    }
                }
            }
            None => println!("find needs a symbol name"),
        },
        "doc" => match arg {
            Some(a) => println!("{}", cm::symbol_doc(&map, &root, a)),
            None => println!("doc needs a symbol name"),
        },
        "show" => match arg {
            Some(a) => println!("{}", cm::symbol_body(&map, &root, a)),
            None => println!("show needs a symbol name"),
        },
        "callers" => match arg {
            Some(a) => {
                let rows = cm::find_callers(&map, a, 50);
                if rows.is_empty() {
                    println!("no project-internal callers of '{}' found", a);
                } else {
                    for (rel, line) in rows {
                        println!("{}:{}", rel, line);
                    }
                }
            }
            None => println!("callers needs a symbol name"),
        },
        other => println!("unknown subcommand '{}'", other),
    }
}

fn rel_to(arg: &str, root: &Path) -> String {
    let p = Path::new(arg);
    if p.is_absolute() {
        if let Ok(stripped) = p.strip_prefix(root) {
            return stripped.to_string_lossy().to_string();
        }
    }
    arg.trim_start_matches("./").to_string()
}

fn cli_audit(args: &[String]) {
    let cwd = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let path = match args.first() {
        Some(p) => PathBuf::from(p),
        None => match audit::find_transcript(&cwd) {
            Some(p) => p,
            None => {
                println!("no transcript found for this project (pass a path explicitly)");
                return;
            }
        },
    };
    let text = match std::fs::read_to_string(&path) {
        Ok(t) => t,
        Err(e) => {
            println!("cannot read transcript {}: {}", path.display(), e);
            return;
        }
    };
    let a = audit::analyze(text.lines().map(|s| s.to_string()));
    println!("{}", audit::render_report(&a));
}

fn cli_guardctl(args: &[String]) {
    let action = args.first().map(|s| s.as_str()).unwrap_or("status");
    let flag = state::runtime_base_dir().join("disabled");
    match action {
        "off" => {
            let _ = std::fs::create_dir_all(state::runtime_base_dir());
            let _ = std::fs::write(&flag, "");
            println!("guards: DISABLED (re-enable with `token-diet on`)");
        }
        "on" => {
            let _ = std::fs::remove_file(&flag);
            println!("guards: ENABLED");
        }
        _ => {
            let enabled = !flag.exists();
            println!("guards: {}", if enabled { "ENABLED" } else { "DISABLED" });
            let base = state::runtime_base_dir();
            let mut saved: i64 = 0;
            if let Ok(rd) = std::fs::read_dir(&base) {
                for e in rd.flatten() {
                    let name = e.file_name().to_string_lossy().to_string();
                    if name.starts_with("state-") && name.ends_with(".json") {
                        let st = state::load_state(&e.path());
                        saved += st.saved_chars;
                    }
                }
            }
            if saved > 0 {
                println!(
                    "hook savings: ~{} tokens of tool output trimmed ({}KB)",
                    saved / 4,
                    saved / 1000
                );
            }
            let logs = log_dir();
            if let Ok(rd) = std::fs::read_dir(&logs) {
                let files: Vec<_> = rd.flatten().collect();
                let bytes: u64 = files
                    .iter()
                    .filter_map(|e| e.metadata().ok().map(|m| m.len()))
                    .sum();
                if !files.is_empty() {
                    println!(
                        "saved full logs: {} files, {}KB in {}",
                        files.len(),
                        bytes / 1000,
                        logs.display()
                    );
                }
            }
        }
    }
}
