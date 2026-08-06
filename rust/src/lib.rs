//! token-saver: a deterministic, LLM-free token-saving harness for Claude Code.
//!
//! Layering mirrors the original Python implementation:
//! - pure logic: `rewrite` (output), `guard` (decisions), `codemap` (structure)
//! - plumbing: `json`, `scan`, `state`
//! - entry: `main.rs` dispatches hook events read from stdin
//!
//! Non-negotiable invariants:
//! - fail-open: a harness bug must never break the user's session
//! - deny-once: the second occurrence of the same soft-guard key always allows
//! - every rewrite is lossless or pointer-preserving

pub mod audit;
pub mod codemap;
pub mod guard;
pub mod json;
pub mod rewrite;
pub mod scan;
pub mod state;
