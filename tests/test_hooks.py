"""Integration tests for the hook entry layer. Verifies the stdin/stdout contract and state persistence."""
import importlib
import io
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins" / "token-saver" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import tslib


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolate XDG_RUNTIME_DIR for the test and reload common."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    import common
    importlib.reload(common)
    yield tmp_path
    importlib.reload(common)


def run_hook(module_name, payload, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    mod = importlib.import_module(module_name)
    mod.main()
    out = capsys.readouterr().out.strip()
    return json.loads(out) if out else None


# ---------------------------------------------------------------- guard.py

def test_guard_hard_deny(env, monkeypatch, capsys):
    out = run_hook("guard", {
        "session_id": "s1", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "cat package-lock.json"},
    }, monkeypatch, capsys)
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert hso["permissionDecisionReason"].startswith("[token-saver]")


def test_guard_allow_is_silent(env, monkeypatch, capsys):
    out = run_hook("guard", {
        "session_id": "s1", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "ls -la"},
    }, monkeypatch, capsys)
    assert out is None


def test_guard_soft_deny_persists_across_invocations(env, monkeypatch, capsys):
    payload = {"session_id": "s2", "cwd": "/tmp",
               "tool_name": "Bash", "tool_input": {"command": "npm install"}}
    first = run_hook("guard", payload, monkeypatch, capsys)
    assert first["hookSpecificOutput"]["permissionDecision"] == "deny"
    second = run_hook("guard", payload, monkeypatch, capsys)
    assert second is None  # deny-once takes effect across invocations via the state file


def test_guard_grep_and_write(env, monkeypatch, capsys, tmp_path):
    out = run_hook("guard", {
        "session_id": "s3", "cwd": "/tmp",
        "tool_name": "Grep", "tool_input": {"pattern": "x", "output_mode": "content"},
    }, monkeypatch, capsys)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    big = tmp_path / "big.ts"
    big.write_text("x" * 20_000)
    out = run_hook("guard", {
        "session_id": "s3", "cwd": str(tmp_path),
        "tool_name": "Write", "tool_input": {"file_path": str(big), "content": "y"},
    }, monkeypatch, capsys)
    assert "Edit" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_guard_disabled_flag(env, monkeypatch, capsys):
    import common
    Path(common.DISABLED_FLAG).parent.mkdir(parents=True, exist_ok=True)
    Path(common.DISABLED_FLAG).write_text("off")
    out = run_hook("guard", {
        "session_id": "s4", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "cat package-lock.json"},
    }, monkeypatch, capsys)
    assert out is None


# ---------------------------------------------------------------- post_tool.py

def test_post_tool_truncates_long_bash_output(env, monkeypatch, capsys):
    long_text = "\n".join(f"line {i}: " + "z" * 90 for i in range(400))
    out = run_hook("post_tool", {
        "session_id": "s5", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "fake build"},
        "tool_output": {"content": long_text, "isError": False},
    }, monkeypatch, capsys)
    updated = out["hookSpecificOutput"]["updatedToolOutput"]
    assert len(updated["content"]) < len(long_text) // 3
    assert updated["isError"] is False
    log_path = updated["content"].split("full output: ")[1].splitlines()[0]
    assert Path(log_path.strip()).read_text() == long_text  # the full text has been stashed away


def test_post_tool_short_output_untouched(env, monkeypatch, capsys):
    out = run_hook("post_tool", {
        "session_id": "s5", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "ls"},
        "tool_output": {"content": "a\nb\n", "isError": False},
    }, monkeypatch, capsys)
    assert out is None


def test_post_tool_records_read_then_guard_blocks_reread(env, monkeypatch, capsys, tmp_path):
    f = tmp_path / "mod.py"
    f.write_text("print('hi')\n")
    assert run_hook("post_tool", {
        "session_id": "s6", "cwd": str(tmp_path),
        "tool_name": "Read", "tool_input": {"file_path": str(f)},
        "tool_output": {"content": "…", "isError": False},
    }, monkeypatch, capsys) is None
    out = run_hook("guard", {
        "session_id": "s6", "cwd": str(tmp_path),
        "tool_name": "Read", "tool_input": {"file_path": str(f)},
    }, monkeypatch, capsys)
    assert "already in context" in out["hookSpecificOutput"]["permissionDecisionReason"]


# ---------------------------------------------------------------- session_start.py

def test_session_start_injects_creed(env, monkeypatch, capsys):
    out = run_hook("session_start", {"session_id": "s7", "source": "startup"},
                   monkeypatch, capsys)
    assert "Frugal-context" in out["hookSpecificOutput"]["additionalContext"]


def test_session_start_clear_resets_state(env, monkeypatch, capsys):
    sp = tslib.state_path("s8")
    st = tslib.new_state()
    st["denied_once"]["bash:npm install"] = True
    assert tslib.save_state(sp, st)
    run_hook("session_start", {"session_id": "s8", "source": "clear"}, monkeypatch, capsys)
    assert tslib.load_state(sp)["denied_once"] == {}


def test_session_start_resume_is_silent(env, monkeypatch, capsys):
    out = run_hook("session_start", {"session_id": "s9", "source": "resume"},
                   monkeypatch, capsys)
    assert out is None


# ---------------------------------------------------------------- context_probe.py

def make_transcript(tmp_path, cache_read):
    line = json.dumps({"type": "assistant", "message": {"usage": {
        "input_tokens": 500, "output_tokens": 10,
        "cache_read_input_tokens": cache_read, "cache_creation_input_tokens": 0}}})
    p = tmp_path / "t.jsonl"
    p.write_text(line + "\n")
    return p


def test_context_probe_nudges_once(env, monkeypatch, capsys, tmp_path):
    tp = make_transcript(tmp_path, 120_000)
    payload = {"session_id": "s10", "transcript_path": str(tp)}
    out = run_hook("context_probe", payload, monkeypatch, capsys)
    assert "100k" in out["hookSpecificOutput"]["additionalContext"]
    assert run_hook("context_probe", payload, monkeypatch, capsys) is None


def test_context_probe_quiet_below_threshold(env, monkeypatch, capsys, tmp_path):
    tp = make_transcript(tmp_path, 10_000)
    out = run_hook("context_probe", {"session_id": "s11", "transcript_path": str(tp)},
                   monkeypatch, capsys)
    assert out is None


# ---------------------------------------------------------------- guardctl.py / audit.py

def test_guardctl_off_on_status(env, capsys):
    import guardctl
    importlib.reload(guardctl)
    assert guardctl.main(["guardctl.py", "off"]) == 0
    assert guardctl.main(["guardctl.py", "status"]) == 0
    assert "DISABLED" in capsys.readouterr().out
    assert guardctl.main(["guardctl.py", "on"]) == 0
    guardctl.main(["guardctl.py", "status"])
    assert "ENABLED" in capsys.readouterr().out
    assert guardctl.main(["guardctl.py", "bogus"]) == 1


def test_audit_cli(env, capsys, tmp_path):
    import audit
    tp = make_transcript(tmp_path, 50_000)
    assert audit.main(["audit.py", str(tp)]) == 0
    out = capsys.readouterr().out
    assert "token-saver audit" in out
    assert audit.main(["audit.py", str(tmp_path / "nope.jsonl")]) == 1


# ---------------------------------------------------------------- codemap integration

def test_guard_read_deny_points_to_codemap_cli(env, monkeypatch, capsys, tmp_path):
    big = tmp_path / "big.py"
    big.write_text("\n".join(f"x{i} = {i}" for i in range(700)))
    out = run_hook("guard", {
        "session_id": "s20", "cwd": str(tmp_path),
        "tool_name": "Read", "tool_input": {"file_path": str(big)},
    }, monkeypatch, capsys)
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "codemap.py outline" in reason


def test_session_start_creed_mentions_codemap(env, monkeypatch, capsys):
    out = run_hook("session_start", {"session_id": "s21", "source": "startup"},
                   monkeypatch, capsys)
    assert "codemap.py" in out["hookSpecificOutput"]["additionalContext"]


# ---------------------------------------------------------------- output hygiene / dedup / caps

def test_post_tool_cleans_ansi_and_repeats(env, monkeypatch, capsys):
    noisy = "\x1b[32mok\x1b[0m\n" + "same line\n" * 40 + "end\n"
    out = run_hook("post_tool", {
        "session_id": "s30", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "fake progress"},
        "tool_output": {"content": noisy, "isError": False},
    }, monkeypatch, capsys)
    content = out["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert "\x1b" not in content
    assert content.count("same line") == 1
    assert "40x" in content


def test_post_tool_dedups_identical_repeat(env, monkeypatch, capsys):
    payload = {
        "session_id": "s31", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "git diff"},
        "tool_output": {"content": "\n".join(f"diff line {i}" for i in range(60)),
                        "isError": False},
    }
    assert run_hook("post_tool", payload, monkeypatch, capsys) is None
    out = run_hook("post_tool", payload, monkeypatch, capsys)
    content = out["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert "identical" in content
    assert len(content) < 200


def test_post_tool_caps_grep_flood_keeping_pointers(env, monkeypatch, capsys):
    out = run_hook("post_tool", {
        "session_id": "s32", "cwd": "/tmp",
        "tool_name": "Grep", "tool_input": {"pattern": "x"},
        "tool_output": {"content": "\n".join(f"f{i}.py:{i}: x" for i in range(200)),
                        "isError": False},
    }, monkeypatch, capsys)
    content = out["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert f"+{200 - tslib.GREP_FULL_LINES} more" in content
    assert "f100.py:100" in content             # pointers survive the cap
    assert "more files" in content              # overlong pointer lists degrade to a count


def test_post_tool_caps_glob_flood(env, monkeypatch, capsys):
    out = run_hook("post_tool", {
        "session_id": "s33", "cwd": "/tmp",
        "tool_name": "Glob", "tool_input": {"pattern": "**/*.py"},
        "tool_output": {"content": "\n".join(f"/p/f{i}.py" for i in range(100)),
                        "isError": False},
    }, monkeypatch, capsys)
    content = out["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert "+60 more" in content


def test_post_tool_short_grep_untouched(env, monkeypatch, capsys):
    assert run_hook("post_tool", {
        "session_id": "s34", "cwd": "/tmp",
        "tool_name": "Grep", "tool_input": {"pattern": "x"},
        "tool_output": {"content": "a.py:1: x\n", "isError": False},
    }, monkeypatch, capsys) is None


def test_edit_then_full_read_is_nudged_once(env, monkeypatch, capsys, tmp_path):
    f = tmp_path / "mod.py"
    f.write_text("print('v2')\n")
    assert run_hook("post_tool", {
        "session_id": "s35", "cwd": str(tmp_path),
        "tool_name": "Edit", "tool_input": {"file_path": str(f)},
        "tool_output": {"content": "ok", "isError": False},
    }, monkeypatch, capsys) is None
    out = run_hook("guard", {
        "session_id": "s35", "cwd": str(tmp_path),
        "tool_name": "Read", "tool_input": {"file_path": str(f)},
    }, monkeypatch, capsys)
    assert "Edit" in out["hookSpecificOutput"]["permissionDecisionReason"]
    assert run_hook("guard", {
        "session_id": "s35", "cwd": str(tmp_path),
        "tool_name": "Read", "tool_input": {"file_path": str(f)},
    }, monkeypatch, capsys) is None


def test_post_tool_truncates_success_output_tighter(env, monkeypatch, capsys):
    long_text = "\n".join(f"test_{i} PASSED padpadpadpadpadpadpadpadpadpadpad" for i in range(700))
    out = run_hook("post_tool", {
        "session_id": "s37", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "fake test run"},
        "tool_output": {"content": long_text, "isError": False},
    }, monkeypatch, capsys)
    content = out["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert len(content) < 4_500
    assert "full output: " in content


def test_post_tool_keeps_more_of_error_output(env, monkeypatch, capsys):
    long_text = "\n".join(f"error[{i}]: something broke padpadpadpadpadpadpadpad" for i in range(700))
    out = run_hook("post_tool", {
        "session_id": "s38", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "fake failing build"},
        "tool_output": {"content": long_text, "isError": True},
    }, monkeypatch, capsys)
    content = out["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert 5_500 < len(content) < 8_500        # errors keep the generous head+tail


def test_post_tool_collapses_green_test_progress(env, monkeypatch, capsys):
    text = ("===== test session starts =====\ncollected 200 items\n\n"
            + "\n".join(f"tests/test_m.py::test_case_{i} PASSED [ {i % 100}%]" for i in range(200))
            + "\n\n===== 200 passed in 1.02s =====\n")
    out = run_hook("post_tool", {
        "session_id": "s40", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "pytest -v"},
        "tool_output": {"content": text, "isError": False},
    }, monkeypatch, capsys)
    content = out["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert len(content) < 600                       # 200 PASSED lines -> one marker
    assert "200 passed in" in content               # the summary survives
    assert "::test_case_7 " not in content
    log_path = content.split("full list: ")[1].split("\n")[0].strip()
    assert Path(log_path).read_text() == text       # the per-test list is stashed, not lost


def test_post_tool_failing_run_keeps_detail(env, monkeypatch, capsys):
    text = ("\n".join(f"tests/test_m.py::test_case_{i} PASSED" for i in range(40))
            + "\ntests/test_m.py::test_bad FAILED\nE  assert 1 == 2\n1 failed, 40 passed\n")
    out = run_hook("post_tool", {
        "session_id": "s41", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "pytest -v"},
        "tool_output": {"content": text, "isError": True},
    }, monkeypatch, capsys)
    content = (out or {}).get("hookSpecificOutput", {}).get(
        "updatedToolOutput", {}).get("content", text)
    assert "test_bad FAILED" in content             # error runs are never collapsed
    assert "::test_case_7 " in content


def test_post_tool_caps_long_diff_keeping_hunk_pointers(env, monkeypatch, capsys):
    parts = []
    for f in range(3):
        parts += [f"diff --git a/file{f}.py b/file{f}.py", f"--- a/file{f}.py", f"+++ b/file{f}.py"]
        for h in range(6):
            start = 5 + h * 40
            parts.append(f"@@ -{start},3 +{start},9 @@")
            parts += [f"+    added_{f}_{h}_{k} = compute_value({k})  # padpadpad" for k in range(9)]
    text = "\n".join(parts) + "\n"
    out = run_hook("post_tool", {
        "session_id": "s42", "cwd": "/tmp",
        "tool_name": "Bash", "tool_input": {"command": "git diff HEAD~1"},
        "tool_output": {"content": text, "isError": False},
    }, monkeypatch, capsys)
    content = out["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert len(content) < len(text) // 2
    assert "@@ -5,3 +5,9 @@" in content             # leading hunks verbatim
    assert "file2.py:@" in content                  # the rest kept as hunk pointers
    assert "full diff: " in content                 # full text is stashed with a path


def test_guard_blocks_show_of_just_edited_symbol(env, monkeypatch, capsys, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "mod.py").write_text("def target_fn():\n    return 1\n")
    import codemaplib as cml
    cml.save_map(cml.cache_path(str(proj)), cml.build_map(str(proj)))
    run_hook("post_tool", {
        "session_id": "s50", "cwd": str(proj),
        "tool_name": "Edit", "tool_input": {"file_path": str(proj / "mod.py")},
    }, monkeypatch, capsys)
    out = run_hook("guard", {
        "session_id": "s50", "cwd": str(proj),
        "tool_name": "Bash",
        "tool_input": {"command": "python3 /x/codemap.py show target_fn"},
    }, monkeypatch, capsys)
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "already in your context" in hso["permissionDecisionReason"]


def test_guard_show_without_codemap_cache_is_allowed(env, monkeypatch, capsys, tmp_path):
    proj = tmp_path / "nocache"
    proj.mkdir()
    out = run_hook("guard", {
        "session_id": "s51", "cwd": str(proj),
        "tool_name": "Bash",
        "tool_input": {"command": "python3 /x/codemap.py show anything"},
    }, monkeypatch, capsys)
    assert out is None                           # no cache -> resolve fails -> fail-open


def test_post_tool_emits_drift_for_evolving_output(env, monkeypatch, capsys):
    base = "\n".join(f"stable line {i} padpadpadpad" for i in range(40))
    payload = {"session_id": "s60", "cwd": "/tmp", "tool_name": "Bash",
               "tool_input": {"command": "git status"},
               "tool_output": {"content": base + "\n\tmodified:   one.py\n", "isError": False}}
    run_hook("post_tool", payload, monkeypatch, capsys)
    payload["tool_output"] = {"content": base + "\n\tmodified:   one.py\n\tmodified:   two.py\n",
                              "isError": False}
    out = run_hook("post_tool", payload, monkeypatch, capsys)
    content = out["hookSpecificOutput"]["updatedToolOutput"]["content"]
    assert "two.py" in content and "drift" in content
    assert "stable line 5" not in content        # unchanged bulk not repeated


def test_guardctl_status_reports_savings(env, capsys):
    sp = tslib.state_path("s36")
    assert tslib.save_state(sp, tslib.add_saved(tslib.new_state(), 8_000))
    import guardctl
    importlib.reload(guardctl)
    guardctl.main(["guardctl.py", "status"])
    assert "hook savings" in capsys.readouterr().out
