"""Tests for tslib (pure guard decision logic).

Decisions come back as (action, reason) tuples. action is "allow" | "deny".
Soft guards are deny-once: the second occurrence of the same key is always
allowed (an explicit override by the model).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "token-saver" / "scripts"))

import tslib


def fresh_state():
    return tslib.new_state()


class FakeStat:
    """Stand-in for stat_fn. path -> (exists, size_bytes, mtime, line_count)"""

    def __init__(self, table):
        self.table = table

    def __call__(self, path):
        return self.table.get(path, (False, 0, 0.0, 0))


# ---------------------------------------------------------------- Bash: hard deny

def test_bash_cat_lockfile_denied():
    d, _ = tslib.check_bash("cat package-lock.json", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "deny"
    assert "jq" in d[1] or "grep" in d[1]


def test_bash_cat_lockfile_denied_with_path_prefix():
    d, _ = tslib.check_bash("cat ./frontend/pnpm-lock.yaml", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "deny"


def test_bash_head_lockfile_allowed():
    # head/tail output is bounded, so it is allowed
    d, _ = tslib.check_bash("head -20 package-lock.json", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "allow"


def test_bash_cat_minified_denied():
    d, _ = tslib.check_bash("cat dist/app.min.js", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "deny"


def test_bash_cat_node_modules_denied():
    d, _ = tslib.check_bash("cat node_modules/react/index.js", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "deny"


def test_bash_tail_f_denied():
    d, _ = tslib.check_bash("tail -f /var/log/app.log", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "deny"


def test_bash_watch_denied():
    d, _ = tslib.check_bash("watch ls", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "deny"


def test_bash_bare_find_denied():
    d, _ = tslib.check_bash("find .", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "deny"


def test_bash_find_with_name_allowed():
    d, _ = tslib.check_bash("find . -name '*.py'", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "allow"


def test_bash_find_with_maxdepth_allowed():
    d, _ = tslib.check_bash("find . -maxdepth 2", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "allow"


def test_bash_cat_huge_file_denied():
    stat = FakeStat({"/big.txt": (True, 500_000, 1.0, 9000)})
    d, _ = tslib.check_bash("cat /big.txt", fresh_state(), stat_fn=stat)
    assert d[0] == "deny"


def test_bash_cat_small_file_allowed():
    stat = FakeStat({"/small.txt": (True, 3_000, 1.0, 80)})
    d, _ = tslib.check_bash("cat /small.txt", fresh_state(), stat_fn=stat)
    assert d[0] == "allow"


# ---------------------------------------------------------------- Bash: soft deny-once

def test_bash_npm_install_soft_denied_then_allowed():
    st = fresh_state()
    d1, st = tslib.check_bash("npm install", st, stat_fn=FakeStat({}))
    assert d1[0] == "deny"
    assert "tail" in d1[1]
    d2, st = tslib.check_bash("npm install", st, stat_fn=FakeStat({}))
    assert d2[0] == "allow"


def test_bash_npm_install_with_tail_allowed():
    d, _ = tslib.check_bash("npm install 2>&1 | tail -40", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "allow"


def test_bash_pytest_quiet_allowed():
    d, _ = tslib.check_bash("pytest -q tests/", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "allow"


def test_bash_cargo_build_soft_denied():
    d, _ = tslib.check_bash("cargo build", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "deny"


def test_bash_redirect_to_file_allowed():
    d, _ = tslib.check_bash("cargo build > /tmp/build.log 2>&1", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "allow"


def test_bash_git_log_unbounded_soft_denied():
    st = fresh_state()
    d1, st = tslib.check_bash("git log", st, stat_fn=FakeStat({}))
    assert d1[0] == "deny"
    d2, st = tslib.check_bash("git log", st, stat_fn=FakeStat({}))
    assert d2[0] == "allow"


def test_bash_git_log_bounded_allowed():
    for cmd in ("git log --oneline -20", "git log -n 5", "git log -3"):
        d, _ = tslib.check_bash(cmd, fresh_state(), stat_fn=FakeStat({}))
        assert d[0] == "allow", cmd


def test_bash_grep_r_unfiltered_soft_denied():
    d, _ = tslib.check_bash("grep -r TODO .", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "deny"


def test_bash_grep_r_with_head_allowed():
    d, _ = tslib.check_bash("grep -rn TODO . | head -30", fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "allow"


def test_bash_ordinary_commands_allowed():
    for cmd in ("ls -la", "git status", "git diff --stat", "echo hi", "wc -l foo.py",
                "python3 script.py", "mkdir -p a/b", "jq .version package.json"):
        d, _ = tslib.check_bash(cmd, fresh_state(), stat_fn=FakeStat({}))
        assert d[0] == "allow", cmd


# ---------------------------------------------------------------- Read

def test_read_lockfile_denied():
    stat = FakeStat({"/p/package-lock.json": (True, 900_000, 1.0, 30000)})
    d, _ = tslib.check_read({"file_path": "/p/package-lock.json"}, fresh_state(), stat_fn=stat)
    assert d[0] == "deny"


def test_read_node_modules_denied():
    stat = FakeStat({"/p/node_modules/x/i.js": (True, 5_000, 1.0, 100)})
    d, _ = tslib.check_read({"file_path": "/p/node_modules/x/i.js"}, fresh_state(), stat_fn=stat)
    assert d[0] == "deny"


def test_read_huge_file_unbounded_denied():
    stat = FakeStat({"/p/data.csv": (True, 2_000_000, 1.0, 50000)})
    d, _ = tslib.check_read({"file_path": "/p/data.csv"}, fresh_state(), stat_fn=stat)
    assert d[0] == "deny"


def test_read_huge_file_with_limit_allowed():
    stat = FakeStat({"/p/data.csv": (True, 2_000_000, 1.0, 50000)})
    d, _ = tslib.check_read({"file_path": "/p/data.csv", "limit": 50}, fresh_state(), stat_fn=stat)
    assert d[0] == "allow"


def test_read_long_file_soft_denied_then_allowed():
    stat = FakeStat({"/p/main.py": (True, 40_000, 1.0, 900)})
    st = fresh_state()
    d1, st = tslib.check_read({"file_path": "/p/main.py"}, st, stat_fn=stat)
    assert d1[0] == "deny"
    d2, st = tslib.check_read({"file_path": "/p/main.py"}, st, stat_fn=stat)
    assert d2[0] == "allow"


def test_read_short_file_allowed():
    stat = FakeStat({"/p/util.py": (True, 2_000, 1.0, 60)})
    d, _ = tslib.check_read({"file_path": "/p/util.py"}, fresh_state(), stat_fn=stat)
    assert d[0] == "allow"


def test_reread_unchanged_soft_denied_then_allowed():
    stat = FakeStat({"/p/util.py": (True, 2_000, 5.0, 60)})
    st = fresh_state()
    st = tslib.record_read(st, "/p/util.py", mtime=5.0, full=True)
    d1, st = tslib.check_read({"file_path": "/p/util.py"}, st, stat_fn=stat)
    assert d1[0] == "deny"
    assert "already" in d1[1]
    d2, st = tslib.check_read({"file_path": "/p/util.py"}, st, stat_fn=stat)
    assert d2[0] == "allow"


def test_reread_after_modification_allowed():
    stat = FakeStat({"/p/util.py": (True, 2_000, 9.0, 60)})  # mtime changed
    st = fresh_state()
    st = tslib.record_read(st, "/p/util.py", mtime=5.0, full=True)
    d, _ = tslib.check_read({"file_path": "/p/util.py"}, st, stat_fn=stat)
    assert d[0] == "allow"


def test_partial_read_not_recorded_as_full():
    stat = FakeStat({"/p/util.py": (True, 2_000, 5.0, 60)})
    st = fresh_state()
    st = tslib.record_read(st, "/p/util.py", mtime=5.0, full=False)
    d, _ = tslib.check_read({"file_path": "/p/util.py"}, st, stat_fn=stat)
    assert d[0] == "allow"


# ---------------------------------------------------------------- Grep / Write

def test_grep_content_without_head_limit_soft_denied():
    st = fresh_state()
    d1, st = tslib.check_grep({"pattern": "foo", "output_mode": "content"}, st)
    assert d1[0] == "deny"
    d2, st = tslib.check_grep({"pattern": "foo", "output_mode": "content"}, st)
    assert d2[0] == "allow"


def test_grep_content_with_head_limit_allowed():
    d, _ = tslib.check_grep({"pattern": "foo", "output_mode": "content", "head_limit": 30}, fresh_state())
    assert d[0] == "allow"


def test_grep_files_with_matches_allowed():
    d, _ = tslib.check_grep({"pattern": "foo"}, fresh_state())
    assert d[0] == "allow"


def test_write_large_existing_file_soft_denied():
    stat = FakeStat({"/p/big.ts": (True, 20_000, 1.0, 500)})
    st = fresh_state()
    d1, st = tslib.check_write({"file_path": "/p/big.ts", "content": "x"}, st, stat_fn=stat)
    assert d1[0] == "deny"
    assert "Edit" in d1[1]
    d2, st = tslib.check_write({"file_path": "/p/big.ts", "content": "x"}, st, stat_fn=stat)
    assert d2[0] == "allow"


def test_write_new_file_allowed():
    d, _ = tslib.check_write({"file_path": "/p/new.ts", "content": "x"}, fresh_state(), stat_fn=FakeStat({}))
    assert d[0] == "allow"


def test_write_small_existing_file_allowed():
    stat = FakeStat({"/p/small.ts": (True, 1_000, 1.0, 30)})
    d, _ = tslib.check_write({"file_path": "/p/small.ts", "content": "x"}, fresh_state(), stat_fn=stat)
    assert d[0] == "allow"


# ---------------------------------------------------------------- disable switch

def test_disabled_state_allows_everything():
    st = fresh_state()
    st["enabled"] = False
    d, _ = tslib.check_bash("cat package-lock.json", st, stat_fn=FakeStat({}))
    assert d[0] == "allow"
    d, _ = tslib.check_read({"file_path": "/p/node_modules/x.js"}, st, stat_fn=FakeStat({}))
    assert d[0] == "allow"


# ---------------------------------------------------------------- context pressure detection

def make_usage_line(input_tokens, cache_read, cache_creation):
    import json
    return json.dumps({
        "type": "assistant",
        "message": {
            "usage": {
                "input_tokens": input_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_creation,
                "output_tokens": 100,
            }
        },
    })


def test_context_tokens_from_tail():
    lines = [
        '{"type":"user","message":{"content":"hi"}}',
        make_usage_line(1000, 50_000, 2_000),
    ]
    assert tslib.context_tokens_from_lines(lines) == 53_000


def test_context_tokens_uses_last_assistant():
    lines = [make_usage_line(1000, 10_000, 0), make_usage_line(1000, 90_000, 500)]
    assert tslib.context_tokens_from_lines(lines) == 91_500


def test_context_tokens_none_when_no_usage():
    assert tslib.context_tokens_from_lines(['{"type":"user"}', "not json"]) is None


def test_pick_nudge_fires_once_per_threshold():
    st = fresh_state()
    n1, st = tslib.pick_nudge(105_000, st)
    assert n1 == 100_000
    n2, st = tslib.pick_nudge(106_000, st)
    assert n2 is None  # does not re-fire for the same threshold
    n3, st = tslib.pick_nudge(145_000, st)
    assert n3 == 140_000


def test_pick_nudge_below_threshold():
    n, _ = tslib.pick_nudge(50_000, fresh_state())
    assert n is None


# ---------------------------------------------------------------- output truncation

def test_truncate_short_output_untouched():
    text = "line1\nline2\n"
    new, truncated = tslib.truncate_output(text, log_path="/tmp/x.log")
    assert not truncated
    assert new == text


def test_truncate_long_output():
    text = "\n".join(f"line-{i:05d} " + "x" * 80 for i in range(500))
    new, truncated = tslib.truncate_output(text, log_path="/tmp/x.log")
    assert truncated
    assert len(new) < len(text) // 3
    assert new.startswith("line-00000")          # the head is kept
    assert new.rstrip().endswith("x" * 80)       # the tail is kept too
    assert "line-00499" in new                   # includes the last line
    assert "/tmp/x.log" in new                   # points to the full text
    assert "truncated" in new


def test_truncate_cuts_on_line_boundaries():
    text = "\n".join("y" * 100 for _ in range(300))
    new, truncated = tslib.truncate_output(text, log_path="/tmp/x.log")
    assert truncated
    for chunk in new.split("\n"):
        assert len(chunk) <= 120  # never cut mid-line and create fragments


# ---------------------------------------------------------------- runtime_base_dir

def test_runtime_base_dir_falls_back_to_os_tempdir(monkeypatch, tmp_path):
    """Windows has no /tmp. The fallback must use the OS tempdir."""
    import tempfile
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    base = tslib.runtime_base_dir()
    assert base.startswith(str(tmp_path))
    assert "claude-token-saver" in base


def test_runtime_base_dir_prefers_valid_xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert tslib.runtime_base_dir() == str(tmp_path / "claude-token-saver")


# ---------------------------------------------------------------- codemap integration

def test_read_soft_deny_mentions_codemap_when_available():
    stat = FakeStat({"/p/big.py": (True, 50_000, 1.0, 900)})
    (action, reason), _ = tslib.check_read(
        {"file_path": "/p/big.py"}, fresh_state(), stat_fn=stat, codemap_cmd="CMAP")
    assert action == "deny"
    assert "CMAP outline /p/big.py" in reason


def test_read_soft_deny_without_codemap_keeps_generic_hint():
    stat = FakeStat({"/p/big.py": (True, 50_000, 1.0, 900)})
    (action, reason), _ = tslib.check_read(
        {"file_path": "/p/big.py"}, fresh_state(), stat_fn=stat)
    assert action == "deny"
    assert "Grep" in reason


# ---------------------------------------------------------------- output hygiene

def test_clean_output_strips_ansi():
    cleaned, removed = tslib.clean_output("\x1b[32mPASS\x1b[0m ok\nplain")
    assert "\x1b" not in cleaned
    assert "PASS ok" in cleaned
    assert removed > 0


def test_clean_output_collapses_repeated_lines():
    text = "\n".join(["progress 50%"] * 30 + ["done"])
    cleaned, removed = tslib.clean_output(text)
    assert cleaned.count("progress 50%") == 1
    assert "30x" in cleaned
    assert "done" in cleaned
    assert removed > 0


def test_clean_output_keeps_clean_text_intact():
    assert tslib.clean_output("a\nb\nc") == ("a\nb\nc", 0)


def test_clean_output_leaves_blank_runs_and_short_runs_alone():
    text = "a\n\n\n\n\n\nb\nxx\nxx\nxx"          # blanks + a run shorter than the payoff point
    cleaned, _ = tslib.clean_output(text)
    assert cleaned == text


def test_dedup_output_replaces_second_identical_run():
    st = fresh_state()
    out = "x" * 500
    first, st = tslib.dedup_output("git diff", out, st)
    assert first is None
    second, _ = tslib.dedup_output("git diff", out, st)
    assert second is not None
    assert "identical" in second
    assert len(second) < 200


def test_dedup_output_skips_small_or_changed_output():
    st = fresh_state()
    assert tslib.dedup_output("ls", "tiny", st)[0] is None
    _, st = tslib.dedup_output("git diff", "x" * 500, st)
    again, _ = tslib.dedup_output("git diff", "y" * 500, st)
    assert again is None


def test_dedup_output_state_is_bounded():
    st = fresh_state()
    for i in range(tslib.DEDUP_KEEP + 10):
        _, st = tslib.dedup_output(f"cmd{i}", "z" * 400, st)
    assert len(st["bash_out"]) <= tslib.DEDUP_KEEP


def test_cap_lines_keeps_head_and_counts_rest():
    text = "\n".join(f"m{i}" for i in range(100))
    capped, omitted = tslib.cap_lines(text, 60)
    assert omitted == 40
    assert "+40 more" in capped
    assert capped.splitlines()[0] == "m0"
    assert len(capped.splitlines()) <= 62


def test_cap_lines_short_untouched():
    assert tslib.cap_lines("a\nb", 60) == ("a\nb", 0)


def test_dedup_output_ignores_timing_noise():
    st = fresh_state()
    a = "117 passed in 0.21s at 0x7f3a2b10\n" + "x" * 400
    b = "117 passed in 0.24s at 0x7f3a9c44\n" + "x" * 400
    _, st = tslib.dedup_output("pytest -q", a, st)
    repl, _ = tslib.dedup_output("pytest -q", b, st)
    assert repl is not None
    assert "identical" in repl


def test_dedup_output_never_masks_integer_changes():
    st = fresh_state()
    a = "116 passed in 0.21s\n" + "x" * 400     # 116 -> 117 is a real change
    b = "117 passed in 0.21s\n" + "x" * 400
    _, st = tslib.dedup_output("pytest -q", a, st)
    repl, _ = tslib.dedup_output("pytest -q", b, st)
    assert repl is None


def test_cap_grep_keeps_pointers_for_the_tail():
    text = "\n".join(f"src/f{i}.py:{i}: some matched content here" for i in range(100))
    capped, omitted = tslib.cap_grep(text)
    assert omitted == 100 - tslib.GREP_FULL_LINES
    assert "some matched content" in capped.splitlines()[0]
    assert "src/f99.py:99" in capped            # the tail keeps file:line pointers
    assert "matched content here" not in capped.splitlines()[-1]
    assert len(capped) < len(text) * 2 // 3


def test_cap_grep_groups_pointers_per_file(tmp_path):
    text = "\n".join([f"head{i}.py:1: x" for i in range(tslib.GREP_FULL_LINES)]
                     + [f"same.py:{i}: y" for i in range(10, 40)])
    capped, omitted = tslib.cap_grep(text)
    assert omitted == 30
    assert capped.count("same.py") == 1         # one path, many line numbers


def test_cap_grep_unknown_format_falls_back_to_plain_cap():
    text = "\n".join(f"weird output line {i}" for i in range(100))
    capped, omitted = tslib.cap_grep(text)
    assert omitted == 100 - tslib.CAP_GREP_LINES
    assert "+40 more" in capped


def test_cap_grep_short_untouched():
    assert tslib.cap_grep("a.py:1: x") == ("a.py:1: x", 0)


# ---------------------------------------------------------------- post-edit re-read

def test_read_right_after_edit_is_soft_denied_once():
    st = tslib.record_edit(fresh_state(), "/p/mod.py", 111.0)
    stat = FakeStat({"/p/mod.py": (True, 1_000, 111.0, 50)})
    (a1, r1), st = tslib.check_read({"file_path": "/p/mod.py"}, st, stat_fn=stat)
    assert a1 == "deny"
    assert "Edit" in r1
    (a2, _), _ = tslib.check_read({"file_path": "/p/mod.py"}, st, stat_fn=stat)
    assert a2 == "allow"


def test_read_after_external_change_is_allowed():
    st = tslib.record_edit(fresh_state(), "/p/mod.py", 111.0)
    stat = FakeStat({"/p/mod.py": (True, 1_000, 222.0, 50)})
    (a, _), _ = tslib.check_read({"file_path": "/p/mod.py"}, st, stat_fn=stat)
    assert a == "allow"


def test_sliced_read_after_edit_is_allowed():
    st = tslib.record_edit(fresh_state(), "/p/mod.py", 111.0)
    stat = FakeStat({"/p/mod.py": (True, 1_000, 111.0, 50)})
    (a, _), _ = tslib.check_read(
        {"file_path": "/p/mod.py", "offset": 100, "limit": 40}, st, stat_fn=stat)
    assert a == "allow"


def test_reset_context_memory_clears_edits():
    st = tslib.record_edit(fresh_state(), "/p/x", 1.0)
    assert tslib.reset_context_memory(st)["edits"] == {}


def test_add_saved_accumulates():
    st = tslib.add_saved(tslib.add_saved(fresh_state(), 100), 50)
    assert st["saved_chars"] == 150


def test_show_of_just_edited_symbol_is_nudged_once():
    st = tslib.record_edit(fresh_state(), "/p/mod.py", 111.0)
    stat = FakeStat({"/p/mod.py": (True, 1_000, 111.0, 50)})
    files = {"cap_grep": "/p/mod.py"}
    cmd = "python3 x/codemap.py show cap_grep"
    (a1, r1), st = tslib.check_bash(cmd, st, stat_fn=stat, symbol_file_fn=files.get)
    assert a1 == "deny"
    assert "context" in r1                       # "the new body is already in your context"
    (a2, _), _ = tslib.check_bash(cmd, st, stat_fn=stat, symbol_file_fn=files.get)
    assert a2 == "allow"                         # deny-once


def test_show_of_unedited_symbol_is_allowed():
    st = tslib.record_edit(fresh_state(), "/p/mod.py", 111.0)
    stat = FakeStat({"/p/mod.py": (True, 1_000, 111.0, 50)})
    (a, _), _ = tslib.check_bash("python3 x/codemap.py show other_fn", st,
                                 stat_fn=stat, symbol_file_fn=lambda n: "/p/other.py")
    assert a == "allow"


def test_show_after_external_change_is_allowed():
    st = tslib.record_edit(fresh_state(), "/p/mod.py", 111.0)
    stat = FakeStat({"/p/mod.py": (True, 1_000, 222.0, 50)})   # changed since our Edit
    (a, _), _ = tslib.check_bash("python3 x/codemap.py show cap_grep", st,
                                 stat_fn=stat, symbol_file_fn=lambda n: "/p/mod.py")
    assert a == "allow"


# ---------------------------------------------------------------- progress collapse

def test_collapse_progress_pytest_verbose():
    text = ("===== test session starts =====\ncollected 30 items\n\n"
            + "\n".join(f"tests/test_x.py::test_{i} PASSED [ {i}%]" for i in range(30))
            + "\n\n===== 30 passed in 0.21s =====\n")
    out, n = tslib.collapse_progress(text, "/log/p.log")
    assert n == 30
    assert "::test_3 " not in out                 # per-test lines are gone
    assert "collected 30 items" in out            # headers survive
    assert "30 passed in" in out                  # the summary survives
    assert "/log/p.log" in out and "[token-saver]" in out


def test_collapse_progress_never_touches_failures():
    text = ("\n".join(f"t/a.py::test_{i} PASSED" for i in range(10))
            + "\nt/a.py::test_bad FAILED\n1 failed, 10 passed\n")
    out, n = tslib.collapse_progress(text, "/log/p.log")
    assert "test_bad FAILED" in out


def test_collapse_progress_small_output_untouched():
    text = "tests/a.py::test_ok PASSED\n1 passed\n"
    out, n = tslib.collapse_progress(text, "/log/p.log")
    assert out == text and n == 0


def test_collapse_progress_folds_runner_header_noise():
    text = ("platform linux -- Python 3.11.4, pytest-8.0.0\ncachedir: .pytest_cache\n"
            "rootdir: /repo\nplugins: cov-4.1\ncollected 9 items\n\n"
            + "\n".join(f"t.py::t{i} PASSED" for i in range(9))
            + "\n9 passed in 0.10s\n")
    out, n = tslib.collapse_progress(text, "/l.log")
    assert "cachedir" not in out and "plugins:" not in out
    assert "collected 9 items" in out            # the counts stay
    assert "9 passed" in out


def test_collapse_progress_cargo_and_go():
    text = ("\n".join(f"   Compiling crate{i} v0.1.0" for i in range(6))
            + "\n--- PASS: TestA (0.00s)\n=== RUN   TestB\ntest util::t1 ... ok\n"
            + "PASS\nok  \tpkg\t0.2s\n")
    out, n = tslib.collapse_progress(text, "/l.log")
    assert n >= 8
    assert "ok  \tpkg" in out                     # the go summary line survives


def test_dedup_output_ignores_own_log_path_digest():
    pad = "x" * 300
    a = (f"collected 5 items\n… [token-saver] 30 per-item progress lines omitted"
         f" (run succeeded) — full list: /rt/logs/s1-0123456789.log\n"
         f"5 passed in 0.10s\n{pad}")
    b = a.replace("0123456789.log", "fedcba9876.log").replace("0.10s", "0.14s")
    st = tslib.new_state()
    _, st = tslib.dedup_output("pytest -v", a, st)
    repl, _ = tslib.dedup_output("pytest -v", b, st)
    assert repl is not None      # only our own log digest + timing differ -> still a repeat


def test_clean_output_drops_git_hint_boilerplate():
    text = ('On branch main\nChanges not staged for commit:\n'
            '  (use "git add <file>..." to update what will be committed)\n'
            '  (use "git restore <file>..." to discard changes in working directory)\n'
            '\tmodified:   foo.py\n')
    out, removed = tslib.clean_output(text)
    assert 'use "git add' not in out
    assert "modified:   foo.py" in out and "On branch main" in out
    assert removed > 0


# ---------------------------------------------------------------- delta dedup

def test_delta_output_first_sighting_passes_through():
    st = tslib.new_state()
    r, st = tslib.delta_output("git status", "a\nb\nc\n" * 30, st)
    assert r is None


def test_delta_output_emits_only_changed_lines():
    base = "\n".join(f"line {i} stable" for i in range(40))
    a = base + "\nmodified:   foo.py"
    b = base + "\nmodified:   foo.py\nmodified:   bar.py"
    st = tslib.new_state()
    _, st = tslib.delta_output("git status", a, st)
    r, st = tslib.delta_output("git status", b, st)
    assert r is not None
    assert "bar.py" in r                          # the new line is shown
    assert "line 5 stable" not in r               # unchanged bulk is not repeated
    assert "[token-saver]" in r


def test_delta_output_shows_removed_lines():
    base = "\n".join(f"row {i}" for i in range(30))
    st = tslib.new_state()
    _, st = tslib.delta_output("x", base + "\nmodified:   gone.py", st)
    r, _ = tslib.delta_output("x", base, st)
    assert r is not None and "gone.py" in r       # the disappearance is visible


def test_delta_output_skips_when_mostly_different():
    st = tslib.new_state()
    _, st = tslib.delta_output("x", "\n".join(f"aaa {i}" for i in range(30)), st)
    r, _ = tslib.delta_output("x", "\n".join(f"bbb {i}" for i in range(30)), st)
    assert r is None                              # a rewrite, not an evolution


def test_delta_output_ignores_timing_only_changes():
    base = "\n".join(f"t{i} ok" for i in range(30))
    st = tslib.new_state()
    _, st = tslib.delta_output("pytest", base + "\ndone in 0.10s\nmodified:   a.py", st)
    r, _ = tslib.delta_output("pytest", base + "\ndone in 0.14s\nmodified:   a.py\nplus new", st)
    assert r is not None
    assert "plus new" in r
    assert "0.14s" not in r                       # timing-only lines are not "changes"


# ---------------------------------------------------------------- diff caps

def make_diff(nfiles=2, hunks_per=5, lines_per=12):
    parts = []
    for f in range(nfiles):
        parts += [f"diff --git a/f{f}.py b/f{f}.py", "index 111..222 100644",
                  f"--- a/f{f}.py", f"+++ b/f{f}.py"]
        for h in range(hunks_per):
            start = 10 + h * 30
            parts.append(f"@@ -{start},4 +{start},5 @@ def fn{h}():")
            parts += [f"+    new line {f}-{h}-{k}" for k in range(lines_per)]
    return "\n".join(parts) + "\n"


def test_cap_diff_keeps_every_hunk_location():
    text = make_diff()
    out, omitted = tslib.cap_diff(text, "/log/d.log", full_chars=600)
    assert len(out) < len(text)
    assert omitted > 0
    assert "@@ -10,4 +10,5 @@" in out             # the first hunk stays verbatim
    assert "f1.py:@" in out                       # tail hunks become pointers
    assert "/log/d.log" in out
    for f in range(2):                            # every hunk start is present somewhere
        for h in range(5):
            start = 10 + h * 30
            assert f"+{start},5" in out or f"@{start}" in out


def test_cap_diff_short_diff_untouched():
    text = make_diff(1, 1, 3)
    out, omitted = tslib.cap_diff(text, "/l.log", full_chars=5_000)
    assert out == text and omitted == 0


def test_looks_like_diff():
    assert tslib.looks_like_diff(make_diff())
    assert not tslib.looks_like_diff("hello\nworld\n")
    assert not tslib.looks_like_diff("a\n" * 500)
