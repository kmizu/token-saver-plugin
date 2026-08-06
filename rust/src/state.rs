//! Session state: where it lives, how it is loaded/saved.
//!
//! Invariant: never hardcode /tmp (native Windows has none) and never fail hard —
//! a state problem must degrade to "soft guards off", never to a broken session.

use crate::json::Json;
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone)]
pub struct State {
    pub enabled: bool,
    pub denied_once: BTreeMap<String, bool>,
    /// path -> (mtime, was_full_read)
    pub reads: BTreeMap<String, (f64, bool)>,
    /// path -> post-edit mtime
    pub edits: BTreeMap<String, f64>,
    pub nudged: Vec<i64>,
    /// command digest -> output digest
    pub bash_out: BTreeMap<String, String>,
    /// command digest -> previous output text (bounded)
    pub bash_prev: BTreeMap<String, String>,
    pub saved_chars: i64,
}

impl Default for State {
    fn default() -> Self {
        State {
            enabled: true,
            denied_once: BTreeMap::new(),
            reads: BTreeMap::new(),
            edits: BTreeMap::new(),
            nudged: Vec::new(),
            bash_out: BTreeMap::new(),
            bash_prev: BTreeMap::new(),
            saved_chars: 0,
        }
    }
}

impl State {
    pub fn from_json(v: &Json) -> State {
        let mut st = State::default();
        if let Some(b) = v.get("enabled").and_then(|x| x.as_bool()) {
            st.enabled = b;
        }
        if let Some(m) = v.get("denied_once").and_then(|x| x.as_obj()) {
            for (k, val) in m {
                st.denied_once.insert(k.clone(), val.as_bool().unwrap_or(true));
            }
        }
        if let Some(m) = v.get("reads").and_then(|x| x.as_obj()) {
            for (k, val) in m {
                let mt = val.get("mtime").and_then(|x| x.as_f64()).unwrap_or(0.0);
                let full = val.get("full").and_then(|x| x.as_bool()).unwrap_or(false);
                st.reads.insert(k.clone(), (mt, full));
            }
        }
        if let Some(m) = v.get("edits").and_then(|x| x.as_obj()) {
            for (k, val) in m {
                if let Some(f) = val.as_f64() {
                    st.edits.insert(k.clone(), f);
                }
            }
        }
        if let Some(a) = v.get("nudged").and_then(|x| x.as_arr()) {
            for item in a {
                if let Some(n) = item.as_f64() {
                    st.nudged.push(n as i64);
                }
            }
        }
        if let Some(m) = v.get("bash_out").and_then(|x| x.as_obj()) {
            for (k, val) in m {
                if let Some(s) = val.as_str() {
                    st.bash_out.insert(k.clone(), s.to_string());
                }
            }
        }
        if let Some(m) = v.get("bash_prev").and_then(|x| x.as_obj()) {
            for (k, val) in m {
                if let Some(s) = val.as_str() {
                    st.bash_prev.insert(k.clone(), s.to_string());
                }
            }
        }
        if let Some(n) = v.get("saved_chars").and_then(|x| x.as_f64()) {
            st.saved_chars = n as i64;
        }
        st
    }

    pub fn to_json(&self) -> Json {
        let obj = |m: &BTreeMap<String, String>| {
            Json::Obj(m.iter().map(|(k, v)| (k.clone(), Json::s(v.clone()))).collect())
        };
        Json::obj(vec![
            ("enabled", Json::Bool(self.enabled)),
            (
                "denied_once",
                Json::Obj(
                    self.denied_once
                        .iter()
                        .map(|(k, v)| (k.clone(), Json::Bool(*v)))
                        .collect(),
                ),
            ),
            (
                "reads",
                Json::Obj(
                    self.reads
                        .iter()
                        .map(|(k, (mt, full))| {
                            (
                                k.clone(),
                                Json::obj(vec![
                                    ("mtime", Json::Num(*mt)),
                                    ("full", Json::Bool(*full)),
                                ]),
                            )
                        })
                        .collect(),
                ),
            ),
            (
                "edits",
                Json::Obj(
                    self.edits
                        .iter()
                        .map(|(k, v)| (k.clone(), Json::Num(*v)))
                        .collect(),
                ),
            ),
            (
                "nudged",
                Json::Arr(self.nudged.iter().map(|n| Json::Num(*n as f64)).collect()),
            ),
            ("bash_out", obj(&self.bash_out)),
            ("bash_prev", obj(&self.bash_prev)),
            ("saved_chars", Json::Num(self.saved_chars as f64)),
        ])
    }

    /// After compaction / clear the context is gone: lift the re-read guards.
    pub fn reset_context_memory(&mut self) {
        self.reads.clear();
        self.edits.clear();
        self.nudged.clear();
        self.denied_once.clear();
    }

    pub fn add_saved(&mut self, chars: i64) {
        self.saved_chars += chars.max(0);
    }

    pub fn remember_output(&mut self, cmd_key: &str, out_key: &str, keep: usize) {
        self.bash_out.insert(cmd_key.to_string(), out_key.to_string());
        prune(&mut self.bash_out, keep);
    }

    pub fn remember_text(&mut self, cmd_key: &str, text: &str, keep: usize, max_store: usize) {
        if text.len() <= max_store {
            self.bash_prev.insert(cmd_key.to_string(), text.to_string());
            prune(&mut self.bash_prev, keep);
        }
    }
}

fn prune(map: &mut BTreeMap<String, String>, keep: usize) {
    while map.len() > keep {
        let first = match map.keys().next() {
            Some(k) => k.clone(),
            None => break,
        };
        map.remove(&first);
    }
}

/// XDG_RUNTIME_DIR when usable, else the OS tempdir. Never a hardcoded /tmp.
pub fn runtime_base_dir() -> PathBuf {
    if let Ok(root) = std::env::var("XDG_RUNTIME_DIR") {
        let p = Path::new(&root);
        if p.is_dir() && fs::metadata(p).map(|m| !m.permissions().readonly()).unwrap_or(false) {
            return p.join("claude-token-saver");
        }
    }
    let uid = uid_suffix();
    std::env::temp_dir().join(format!("claude-token-saver-{}", uid))
}

#[cfg(unix)]
fn uid_suffix() -> String {
    // Avoid libc: the uid is only a namespacing detail, and USER is stable enough.
    std::env::var("UID")
        .or_else(|_| std::env::var("USER"))
        .unwrap_or_else(|_| "0".to_string())
}

#[cfg(not(unix))]
fn uid_suffix() -> String {
    std::env::var("USERNAME").unwrap_or_else(|_| "0".to_string())
}

pub fn state_path(session_id: &str) -> PathBuf {
    let safe: String = session_id
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '_' || c == '-' {
                c
            } else {
                '_'
            }
        })
        .collect();
    let name = if safe.is_empty() { "unknown".to_string() } else { safe };
    runtime_base_dir().join(format!("state-{}.json", name))
}

pub fn load_state(path: &Path) -> State {
    match fs::read_to_string(path) {
        Ok(text) => match crate::json::parse(&text) {
            Some(v) => State::from_json(&v),
            None => State::default(),
        },
        Err(_) => State::default(),
    }
}

/// True when saved. Failures are swallowed; the caller disables soft guards.
pub fn save_state(path: &Path, st: &State) -> bool {
    let parent = match path.parent() {
        Some(p) => p,
        None => return false,
    };
    if fs::create_dir_all(parent).is_err() {
        return false;
    }
    let tmp = parent.join(format!(
        "{}.tmp.{}",
        path.file_name().and_then(|s| s.to_str()).unwrap_or("state"),
        std::process::id()
    ));
    if fs::write(&tmp, st.to_json().dump()).is_err() {
        return false;
    }
    fs::rename(&tmp, path).is_ok()
}

/// (exists, size, mtime, line_count). Lines are counted only up to 5MB.
pub fn stat_file(path: &Path) -> (bool, u64, f64, usize) {
    let md = match fs::metadata(path) {
        Ok(m) => m,
        Err(_) => return (false, 0, 0.0, 0),
    };
    let size = md.len();
    let mtime = md
        .modified()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let mut lines = 0usize;
    if size <= 5_000_000 {
        if let Ok(bytes) = fs::read(path) {
            lines = bytes.iter().filter(|b| **b == b'\n').count();
        }
    }
    (true, size, mtime, lines)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn state_roundtrips_through_json() {
        let mut st = State::default();
        st.edits.insert("/p/a.py".into(), 111.0);
        st.reads.insert("/p/b.py".into(), (222.0, true));
        st.denied_once.insert("k".into(), true);
        st.nudged.push(100_000);
        st.add_saved(4_000);
        let back = State::from_json(&crate::json::parse(&st.to_json().dump()).unwrap());
        assert_eq!(back.edits.get("/p/a.py"), Some(&111.0));
        assert_eq!(back.reads.get("/p/b.py"), Some(&(222.0, true)));
        assert_eq!(back.saved_chars, 4_000);
        assert_eq!(back.nudged, vec![100_000]);
    }

    #[test]
    fn reset_clears_context_memory_only() {
        let mut st = State::default();
        st.edits.insert("x".into(), 1.0);
        st.add_saved(50);
        st.reset_context_memory();
        assert!(st.edits.is_empty());
        assert_eq!(st.saved_chars, 50); // the meter is not context memory
    }

    #[test]
    fn state_path_sanitizes_session_id() {
        let p = state_path("abc/../def 1");
        let name = p.file_name().unwrap().to_str().unwrap();
        assert!(!name.contains('/'));
        assert!(name.starts_with("state-"));
    }

    #[test]
    fn prune_keeps_newest_entries_bounded() {
        let mut st = State::default();
        for i in 0..12 {
            st.remember_text(&format!("k{:02}", i), "text", 8, 1_000);
        }
        assert_eq!(st.bash_prev.len(), 8);
    }
}
