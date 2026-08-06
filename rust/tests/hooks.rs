//! Integration tests for the hook entry layer: the real binary, real stdin/stdout,
//! real state files. Mirrors what the Python suite covered before the rewrite.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

fn bin() -> PathBuf {
    // target/debug/deps/<test> -> target/debug/token-saver
    let mut p = std::env::current_exe().unwrap();
    p.pop();
    if p.ends_with("deps") {
        p.pop();
    }
    p.join("token-saver")
}

struct Env {
    dir: PathBuf,
}

impl Env {
    fn new(tag: &str) -> Env {
        let dir = std::env::temp_dir().join(format!(
            "ts-hooks-{}-{}-{}",
            tag,
            std::process::id(),
            line!()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        Env { dir }
    }

    fn run(&self, sub: &str, payload: &str) -> String {
        let mut child = Command::new(bin())
            .arg(sub)
            .env("XDG_RUNTIME_DIR", &self.dir)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("spawn token-saver");
        child
            .stdin
            .as_mut()
            .unwrap()
            .write_all(payload.as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(out.status.success(), "hook must always exit 0 (fail-open)");
        String::from_utf8_lossy(&out.stdout).trim().to_string()
    }

    fn cli(&self, args: &[&str]) -> String {
        let out = Command::new(bin())
            .args(args)
            .env("XDG_RUNTIME_DIR", &self.dir)
            .output()
            .expect("run cli");
        String::from_utf8_lossy(&out.stdout).to_string()
    }
}

impl Drop for Env {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn field(json: &str, path: &[&str]) -> String {
    let mut v = token_saver::json::parse(json).expect("valid json out");
    for k in path {
        v = v.get(k).unwrap_or_else(|| panic!("missing key {} in {}", k, json)).clone();
    }
    match v {
        token_saver::json::Json::Str(s) => s,
        other => other.dump(),
    }
}

// ---------------------------------------------------------------- guard

#[test]
fn guard_denies_lockfile_cat_and_stays_silent_on_allow() {
    let e = Env::new("guard-basic");
    let out = e.run(
        "guard",
        r#"{"session_id":"s1","cwd":"/tmp","tool_name":"Bash","tool_input":{"command":"cat package-lock.json"}}"#,
    );
    assert_eq!(
        field(&out, &["hookSpecificOutput", "permissionDecision"]),
        "deny"
    );
    assert!(field(&out, &["hookSpecificOutput", "permissionDecisionReason"])
        .starts_with("[token-saver]"));

    let allow = e.run(
        "guard",
        r#"{"session_id":"s1","cwd":"/tmp","tool_name":"Bash","tool_input":{"command":"ls -la"}}"#,
    );
    assert!(allow.is_empty(), "an allow must print nothing");
}

#[test]
fn guard_soft_deny_persists_across_invocations() {
    let e = Env::new("deny-once");
    let payload =
        r#"{"session_id":"s2","cwd":"/tmp","tool_name":"Bash","tool_input":{"command":"npm install"}}"#;
    let first = e.run("guard", payload);
    assert_eq!(
        field(&first, &["hookSpecificOutput", "permissionDecision"]),
        "deny"
    );
    let second = e.run("guard", payload);
    assert!(second.is_empty(), "deny-once must allow the repeat");
}

#[test]
fn guard_is_silent_for_unknown_tools_and_bad_input() {
    let e = Env::new("guard-robust");
    assert!(e
        .run(
            "guard",
            r#"{"session_id":"s3","cwd":"/tmp","tool_name":"WebFetch","tool_input":{"url":"x"}}"#
        )
        .is_empty());
    assert!(e.run("guard", "not json at all").is_empty());
    assert!(e.run("guard", "").is_empty());
}

#[test]
fn guard_blocks_reread_after_recorded_read() {
    let e = Env::new("reread");
    let f = e.dir.join("mod.py");
    std::fs::write(&f, "x = 1\n").unwrap();
    let payload = format!(
        r#"{{"session_id":"s4","cwd":"/tmp","tool_name":"Read","tool_input":{{"file_path":"{}"}}}}"#,
        f.display()
    );
    e.run("post-tool", &payload); // records the read
    let out = e.run("guard", &payload);
    assert!(field(&out, &["hookSpecificOutput", "permissionDecisionReason"])
        .contains("already in context"));
}

#[test]
fn guard_nudges_read_right_after_edit() {
    let e = Env::new("edit-read");
    let f = e.dir.join("mod.py");
    std::fs::write(&f, "x = 1\n").unwrap();
    let edit = format!(
        r#"{{"session_id":"s5","cwd":"/tmp","tool_name":"Edit","tool_input":{{"file_path":"{}"}}}}"#,
        f.display()
    );
    e.run("post-tool", &edit);
    let read = format!(
        r#"{{"session_id":"s5","cwd":"/tmp","tool_name":"Read","tool_input":{{"file_path":"{}"}}}}"#,
        f.display()
    );
    let out = e.run("guard", &read);
    assert!(field(&out, &["hookSpecificOutput", "permissionDecisionReason"])
        .contains("Edit already applied"));
}

#[test]
fn guard_blocks_show_of_just_edited_symbol() {
    let e = Env::new("show-edit");
    let proj = e.dir.join("proj");
    std::fs::create_dir_all(&proj).unwrap();
    std::fs::write(proj.join("mod.py"), "def target_fn():\n    return 1\n").unwrap();
    // build the codemap cache the guard consults
    e.cli(&["codemap", "stats", "--root", proj.to_str().unwrap()]);

    let edit = format!(
        r#"{{"session_id":"s6","cwd":"{}","tool_name":"Edit","tool_input":{{"file_path":"{}"}}}}"#,
        proj.display(),
        proj.join("mod.py").display()
    );
    e.run("post-tool", &edit);

    let show = format!(
        r#"{{"session_id":"s6","cwd":"{}","tool_name":"Bash","tool_input":{{"command":"token-saver codemap show target_fn"}}}}"#,
        proj.display()
    );
    let out = e.run("guard", &show);
    assert!(field(&out, &["hookSpecificOutput", "permissionDecisionReason"])
        .contains("already in your context"));
}

#[test]
fn guard_show_without_codemap_cache_is_allowed() {
    let e = Env::new("show-nocache");
    let out = e.run(
        "guard",
        r#"{"session_id":"s7","cwd":"/nonexistent","tool_name":"Bash","tool_input":{"command":"token-saver codemap show anything"}}"#,
    );
    assert!(out.is_empty(), "no cache -> resolve fails -> fail-open allow");
}

// ---------------------------------------------------------------- post-tool

fn bash_payload(session: &str, command: &str, content: &str, is_error: bool) -> String {
    token_saver::json::Json::obj(vec![
        ("session_id", token_saver::json::Json::s(session)),
        ("cwd", token_saver::json::Json::s("/tmp")),
        ("tool_name", token_saver::json::Json::s("Bash")),
        (
            "tool_input",
            token_saver::json::Json::obj(vec![("command", token_saver::json::Json::s(command))]),
        ),
        (
            "tool_output",
            token_saver::json::Json::obj(vec![
                ("content", token_saver::json::Json::s(content)),
                ("isError", token_saver::json::Json::Bool(is_error)),
            ]),
        ),
    ])
    .dump()
}

fn updated(out: &str) -> String {
    field(out, &["hookSpecificOutput", "updatedToolOutput", "content"])
}

#[test]
fn post_tool_leaves_short_output_untouched() {
    let e = Env::new("short");
    let out = e.run("post-tool", &bash_payload("p1", "ls", "a\nb\n", false));
    assert!(out.is_empty());
}

#[test]
fn post_tool_truncates_long_output_and_stashes_full_text() {
    let e = Env::new("trunc");
    let long: String = (0..400)
        .map(|i| format!("line {}: {}", i, "z".repeat(90)))
        .collect::<Vec<_>>()
        .join("\n");
    let out = e.run("post-tool", &bash_payload("p2", "fake build", &long, false));
    let content = updated(&out);
    assert!(content.len() < long.len() / 3);
    let path = content
        .split("full output: ")
        .nth(1)
        .and_then(|s| s.lines().next())
        .expect("log pointer present");
    assert_eq!(std::fs::read_to_string(path.trim()).unwrap(), long);
}

#[test]
fn post_tool_cuts_success_tighter_than_errors() {
    let e = Env::new("isolate-err");
    let ok: String = (0..700)
        .map(|i| format!("test_{} PASSED_ITEM padpadpadpadpadpadpadpad", i))
        .collect::<Vec<_>>()
        .join("\n");
    let err: String = (0..700)
        .map(|i| format!("error[{}]: something broke padpadpadpadpadpadpad", i))
        .collect::<Vec<_>>()
        .join("\n");
    let ok_len = updated(&e.run("post-tool", &bash_payload("p3", "run ok", &ok, false))).len();
    let err_len = updated(&e.run("post-tool", &bash_payload("p4", "run err", &err, true))).len();
    assert!(ok_len < 4_500, "success output cut tight: {}", ok_len);
    assert!(err_len > 5_000, "error output keeps detail: {}", err_len);
}

#[test]
fn post_tool_collapses_green_test_progress() {
    let e = Env::new("collapse");
    let mut lines = vec!["===== test session starts =====".to_string(), "collected 200 items".to_string()];
    for i in 0..200 {
        lines.push(format!("tests/test_m.py::test_case_{} PASSED [ {}%]", i, i % 100));
    }
    lines.push("===== 200 passed in 1.02s =====".to_string());
    let text = lines.join("\n");
    let out = e.run("post-tool", &bash_payload("p5", "pytest -v", &text, false));
    let content = updated(&out);
    assert!(content.len() < 600, "200 pass lines -> one marker: {}", content.len());
    assert!(content.contains("200 passed in"));
    assert!(!content.contains("::test_case_7 "));
    let path = content
        .split("full list: ")
        .nth(1)
        .and_then(|s| s.lines().next())
        .expect("log pointer");
    assert_eq!(std::fs::read_to_string(path.trim()).unwrap(), text);
}

#[test]
fn post_tool_failing_run_keeps_diagnostics() {
    let e = Env::new("fail-detail");
    let mut lines: Vec<String> = (0..40)
        .map(|i| format!("tests/test_m.py::test_case_{} PASSED", i))
        .collect();
    lines.push("tests/test_m.py::test_bad FAILED".to_string());
    lines.push("E  assert 1 == 2".to_string());
    lines.push("1 failed, 40 passed".to_string());
    let text = lines.join("\n");
    let out = e.run("post-tool", &bash_payload("p6", "pytest -v", &text, true));
    let content = updated(&out);
    assert!(content.contains("test_bad FAILED"));
    assert!(content.contains("E  assert 1 == 2"));
    assert!(content.contains("1 failed, 40 passed"));
    assert!(!content.contains("::test_case_7 "), "pass lines still fold");
}

#[test]
fn post_tool_dedups_identical_repeat() {
    let e = Env::new("dedup");
    let text: String = (0..80).map(|i| format!("stable row {}", i)).collect::<Vec<_>>().join("\n");
    e.run("post-tool", &bash_payload("p7", "git diff", &text, false));
    let out = e.run("post-tool", &bash_payload("p7", "git diff", &text, false));
    assert!(updated(&out).contains("identical to the previous run"));
}

#[test]
fn post_tool_emits_drift_for_evolving_output() {
    let e = Env::new("drift");
    let base: String = (0..40)
        .map(|i| format!("stable line {} padpadpadpad", i))
        .collect::<Vec<_>>()
        .join("\n");
    e.run(
        "post-tool",
        &bash_payload("p8", "git status", &format!("{}\n\tmodified:   one.py", base), false),
    );
    let out = e.run(
        "post-tool",
        &bash_payload(
            "p8",
            "git status",
            &format!("{}\n\tmodified:   one.py\n\tmodified:   two.py", base),
            false,
        ),
    );
    let content = updated(&out);
    assert!(content.contains("two.py"));
    assert!(content.contains("drift"));
    assert!(!content.contains("stable line 5"));
}

#[test]
fn post_tool_caps_long_diff_keeping_hunk_pointers() {
    let e = Env::new("diffcap");
    let mut parts = Vec::new();
    for f in 0..3 {
        parts.push(format!("diff --git a/file{}.py b/file{}.py", f, f));
        parts.push(format!("--- a/file{}.py", f));
        parts.push(format!("+++ b/file{}.py", f));
        for h in 0..6 {
            let start = 5 + h * 40;
            parts.push(format!("@@ -{},3 +{},9 @@", start, start));
            for k in 0..9 {
                parts.push(format!("+    added_{}_{}_{} = compute_value({})  # padpadpad", f, h, k, k));
            }
        }
    }
    let text = parts.join("\n");
    let out = e.run("post-tool", &bash_payload("p9", "git diff HEAD~1", &text, false));
    let content = updated(&out);
    assert!(content.len() < text.len() / 2);
    assert!(content.contains("@@ -5,3 +5,9 @@"));
    assert!(content.contains("full diff: "));
    assert!(content.contains(":@") || content.contains("more files"));
}

#[test]
fn post_tool_caps_grep_and_glob_floods() {
    let e = Env::new("caps");
    let grep: String = (0..200)
        .map(|i| format!("f{}.py:{}: x", i, i))
        .collect::<Vec<_>>()
        .join("\n");
    let payload = format!(
        r#"{{"session_id":"pa","cwd":"/tmp","tool_name":"Grep","tool_input":{{"pattern":"x"}},"tool_output":{{"content":{},"isError":false}}}}"#,
        token_saver::json::Json::s(grep.clone()).dump()
    );
    let content = updated(&e.run("post-tool", &payload));
    assert!(content.contains("more matches, pointers only"));
    assert!(content.len() < grep.len() / 2);

    let glob: String = (0..100).map(|i| format!("src/f{}.py", i)).collect::<Vec<_>>().join("\n");
    let gpayload = format!(
        r#"{{"session_id":"pb","cwd":"/tmp","tool_name":"Glob","tool_input":{{"pattern":"**/*.py"}},"tool_output":{{"content":{},"isError":false}}}}"#,
        token_saver::json::Json::s(glob).dump()
    );
    assert!(updated(&e.run("post-tool", &gpayload)).contains("more lines omitted"));
}

#[test]
fn post_tool_preserves_sibling_fields_of_tool_output() {
    let e = Env::new("shape");
    let long: String = (0..400)
        .map(|i| format!("line {}: {}", i, "z".repeat(90)))
        .collect::<Vec<_>>()
        .join("\n");
    let out = e.run("post-tool", &bash_payload("pc", "build", &long, false));
    // isError must survive the rewrite so downstream logic still sees it
    assert_eq!(
        field(&out, &["hookSpecificOutput", "updatedToolOutput", "isError"]),
        "false"
    );
}

// ---------------------------------------------------------------- session/probe

#[test]
fn session_start_injects_creed_and_resets_on_clear() {
    let e = Env::new("session");
    let out = e.run("session-start", r#"{"session_id":"q1","source":"startup"}"#);
    let creed = field(&out, &["hookSpecificOutput", "additionalContext"]);
    assert!(creed.contains("[token-saver]"));
    assert!(creed.contains("overview"));
    assert!(creed.contains("doc <symbol>"));

    // a recorded read is forgotten after /clear
    let f = e.dir.join("m.py");
    std::fs::write(&f, "x = 1\n").unwrap();
    let read = format!(
        r#"{{"session_id":"q1","cwd":"/tmp","tool_name":"Read","tool_input":{{"file_path":"{}"}}}}"#,
        f.display()
    );
    e.run("post-tool", &read);
    e.run("session-start", r#"{"session_id":"q1","source":"clear"}"#);
    assert!(e.run("guard", &read).is_empty(), "clear lifts the re-read guard");
}

#[test]
fn session_start_is_silent_on_resume() {
    let e = Env::new("resume");
    assert!(e.run("session-start", r#"{"session_id":"q2","source":"resume"}"#).is_empty());
}

#[test]
fn context_probe_nudges_once_per_threshold() {
    let e = Env::new("probe");
    let t = e.dir.join("transcript.jsonl");
    std::fs::write(
        &t,
        r#"{"type":"assistant","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":150000,"cache_creation_input_tokens":0}}}"#,
    )
    .unwrap();
    let payload = format!(
        r#"{{"session_id":"q3","transcript_path":"{}"}}"#,
        t.display()
    );
    let out = e.run("context-probe", &payload);
    assert!(field(&out, &["hookSpecificOutput", "additionalContext"]).contains("crossed 140k"));
    assert!(e.run("context-probe", &payload).is_empty(), "nudges fire once");
}

#[test]
fn context_probe_quiet_below_threshold() {
    let e = Env::new("probe-quiet");
    let t = e.dir.join("t.jsonl");
    std::fs::write(
        &t,
        r#"{"type":"assistant","message":{"usage":{"input_tokens":10,"cache_read_input_tokens":5000}}}"#,
    )
    .unwrap();
    assert!(e
        .run(
            "context-probe",
            &format!(r#"{{"session_id":"q4","transcript_path":"{}"}}"#, t.display())
        )
        .is_empty());
}

// ---------------------------------------------------------------- CLIs

#[test]
fn guardctl_off_on_status_roundtrip() {
    let e = Env::new("guardctl");
    assert!(e.cli(&["guardctl", "status"]).contains("ENABLED"));
    assert!(e.cli(&["guardctl", "off"]).contains("DISABLED"));
    // while disabled, hard guards stay quiet too
    assert!(e
        .run(
            "guard",
            r#"{"session_id":"g1","cwd":"/tmp","tool_name":"Bash","tool_input":{"command":"cat package-lock.json"}}"#
        )
        .is_empty());
    assert!(e.cli(&["guardctl", "on"]).contains("ENABLED"));
}

#[test]
fn guardctl_status_reports_savings() {
    let e = Env::new("savings");
    let long: String = (0..400)
        .map(|i| format!("line {}: {}", i, "z".repeat(90)))
        .collect::<Vec<_>>()
        .join("\n");
    e.run("post-tool", &bash_payload("sv", "build", &long, false));
    assert!(e.cli(&["guardctl", "status"]).contains("hook savings"));
}

#[test]
fn codemap_cli_covers_every_subcommand() {
    let e = Env::new("cm-cli");
    let proj = e.dir.join("proj");
    std::fs::create_dir_all(proj.join("src")).unwrap();
    std::fs::write(
        proj.join("src/app.py"),
        "def helper(a, b=1):\n    \"\"\"Do the thing.\"\"\"\n    return a + b\n\n\ndef caller():\n    return helper(1)\n",
    )
    .unwrap();
    let root = proj.to_str().unwrap();

    assert!(e.cli(&["codemap", "stats", "--root", root]).contains("files=1"));
    assert!(e.cli(&["codemap", "overview", "--root", root]).contains("app.py"));
    let outline = e.cli(&["codemap", "outline", "src/app.py", "--root", root]);
    assert!(outline.contains("helper(a, b)"));
    assert!(e.cli(&["codemap", "find", "helper", "--root", root]).contains("src/app.py:1"));
    let doc = e.cli(&["codemap", "doc", "helper", "--root", root]);
    assert!(doc.contains("Do the thing."));
    assert!(!doc.contains("return a + b"));
    let show = e.cli(&["codemap", "show", "helper", "--root", root]);
    assert!(show.contains("return a + b"));
    assert!(e.cli(&["codemap", "callers", "helper", "--root", root]).contains("src/app.py:7"));
    assert!(e.cli(&["codemap", "show", "nope", "--root", root]).contains("no symbol"));
}

#[test]
fn audit_cli_reports_on_a_transcript() {
    let e = Env::new("audit");
    let t = e.dir.join("t.jsonl");
    std::fs::write(&t, format!("{}\n{}\n",
        r#"{"type":"assistant","message":{"usage":{"input_tokens":10,"output_tokens":5,"cache_read_input_tokens":1000},"content":[{"type":"tool_use","id":"u1","name":"Read","input":{"file_path":"/p/x.py"}}]}}"#,
        r#"{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"u1","content":"AAAAAAAA"}]}}"#)).unwrap();
    let out = e.cli(&["audit", t.to_str().unwrap()]);
    assert!(out.contains("token-saver audit"));
    assert!(out.contains("turns=1"));
}

#[test]
fn unknown_subcommand_exits_zero() {
    let e = Env::new("unknown");
    let out = Command::new(bin())
        .arg("nonsense")
        .env("XDG_RUNTIME_DIR", &e.dir)
        .output()
        .unwrap();
    assert!(out.status.success(), "must never break the session");
}

#[test]
fn state_lives_under_the_runtime_dir_not_slash_tmp() {
    let e = Env::new("statedir");
    e.run(
        "guard",
        r#"{"session_id":"loc","cwd":"/tmp","tool_name":"Bash","tool_input":{"command":"npm install"}}"#,
    );
    let base: PathBuf = Path::new(&e.dir).join("claude-token-saver");
    assert!(base.join("state-loc.json").exists(), "state under XDG_RUNTIME_DIR");
}
