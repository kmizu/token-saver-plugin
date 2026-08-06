"""Tests for auditlib (token-consumption analysis of session transcripts)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "token-saver" / "scripts"))

import auditlib


def assistant_line(tool_uses=None, usage=None):
    content = [{"type": "text", "text": "ok"}]
    for tu in tool_uses or []:
        content.append({"type": "tool_use", "id": tu["id"], "name": tu["name"], "input": tu["input"]})
    return json.dumps({
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": content,
            "usage": usage or {
                "input_tokens": 10, "output_tokens": 50,
                "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 200,
            },
        },
    })


def tool_result_line(tool_use_id, text):
    return json.dumps({
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_use_id,
                         "content": [{"type": "text", "text": text}]}],
        },
    })


def sample_lines():
    return [
        assistant_line(
            tool_uses=[{"id": "t1", "name": "Bash", "input": {"command": "npm test"}}],
            usage={"input_tokens": 20, "output_tokens": 100,
                   "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 300},
        ),
        tool_result_line("t1", "x" * 8000),  # a heavy result of ≈2000 tokens
        assistant_line(
            tool_uses=[
                {"id": "t2", "name": "Read", "input": {"file_path": "/p/a.py"}},
                {"id": "t3", "name": "Read", "input": {"file_path": "/p/a.py"}},
            ],
            usage={"input_tokens": 30, "output_tokens": 60,
                   "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 100},
        ),
        tool_result_line("t2", "y" * 400),
        tool_result_line("t3", "y" * 400),
        "not-json-line",
    ]


def test_analyze_totals():
    a = auditlib.analyze(sample_lines())
    assert a["turns"] == 2
    assert a["output_tokens"] == 160
    assert a["cache_read"] == 14000
    assert a["context_now"] == 30 + 9000 + 100


def test_analyze_tool_counts_and_sizes():
    a = auditlib.analyze(sample_lines())
    assert a["tool_calls"]["Bash"] == 1
    assert a["tool_calls"]["Read"] == 2
    assert a["tool_result_tokens"]["Bash"] >= 1900  # 8000 chars / 4
    assert a["tool_result_tokens"]["Read"] >= 150


def test_analyze_top_results_ranked():
    a = auditlib.analyze(sample_lines())
    top = a["top_results"]
    assert top[0][1] == "Bash"          # the heaviest is the npm test result
    assert "npm test" in top[0][2]
    assert top[0][0] >= top[-1][0]      # descending order


def test_analyze_rereads_detected():
    a = auditlib.analyze(sample_lines())
    assert a["rereads"] == {"/p/a.py": 2}


def test_render_report_is_compact():
    a = auditlib.analyze(sample_lines())
    report = auditlib.render_report(a)
    assert "Bash" in report and "Read" in report
    assert "/p/a.py" in report
    assert len(report.splitlines()) < 45  # a long report would defeat the purpose
