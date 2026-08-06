"""Analyze the token consumption of a session transcript (JSONL).

Makes visible which tool calls fattened the context, feeding into savings moves
(slice reads, grep, delegation to subagents).
Token counts for tool results are chars/4 estimates; usage-derived values are exact.
"""
from __future__ import annotations

import json

TOP_N = 10


def _brief(tool_name: str, tool_input: dict) -> str:
    v = tool_input.get("file_path") or tool_input.get("command") \
        or tool_input.get("pattern") or tool_input.get("prompt") or ""
    v = " ".join(str(v).split())
    return v[:60] + ("…" if len(v) > 60 else "")


def _result_chars(block) -> int:
    content = block.get("content")
    if isinstance(content, str):
        return len(content)
    return len(json.dumps(content, ensure_ascii=False)) if content else 0


def analyze(lines) -> dict:
    turns = 0
    output_tokens = input_fresh = cache_read = cache_creation = 0
    context_now = None
    tool_calls: dict[str, int] = {}
    tool_result_tokens: dict[str, int] = {}
    top: list[tuple[int, str, str]] = []
    use_index: dict[str, tuple[str, str]] = {}  # tool_use_id -> (name, brief)
    read_paths: dict[str, int] = {}

    for line in lines:
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        msg = obj.get("message") or {}
        content = msg.get("content")
        usage = msg.get("usage")

        if obj.get("type") == "assistant" and usage and "input_tokens" in usage:
            turns += 1
            output_tokens += usage.get("output_tokens", 0)
            input_fresh += usage.get("input_tokens", 0)
            cache_read += usage.get("cache_read_input_tokens", 0)
            cache_creation += usage.get("cache_creation_input_tokens", 0)
            context_now = (
                usage.get("input_tokens", 0)
                + usage.get("cache_read_input_tokens", 0)
                + usage.get("cache_creation_input_tokens", 0)
            )

        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                name = block.get("name", "?")
                tin = block.get("input") or {}
                tool_calls[name] = tool_calls.get(name, 0) + 1
                use_index[block.get("id", "")] = (name, _brief(name, tin))
                if name == "Read" and "file_path" in tin:
                    p = tin["file_path"]
                    read_paths[p] = read_paths.get(p, 0) + 1
            elif block.get("type") == "tool_result":
                est = _result_chars(block) // 4
                name, brief = use_index.get(block.get("tool_use_id", ""), ("?", ""))
                tool_result_tokens[name] = tool_result_tokens.get(name, 0) + est
                top.append((est, name, brief))

    top.sort(key=lambda t: -t[0])
    return {
        "turns": turns,
        "output_tokens": output_tokens,
        "input_tokens_fresh": input_fresh,
        "cache_read": cache_read,
        "cache_creation": cache_creation,
        "context_now": context_now,
        "tool_calls": tool_calls,
        "tool_result_tokens": tool_result_tokens,
        "top_results": top[:TOP_N],
        "rereads": {p: n for p, n in read_paths.items() if n > 1},
    }


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def render_report(a: dict) -> str:
    lines = ["== token-saver audit =="]
    ctx = a["context_now"]
    lines.append(
        f"turns={a['turns']}  context_now={_k(ctx) if ctx else '?'}"
        f"  output={_k(a['output_tokens'])}"
    )
    total_in = a["input_tokens_fresh"] + a["cache_read"] + a["cache_creation"]
    if total_in:
        hit = 100 * a["cache_read"] // total_in
        lines.append(
            f"input: fresh={_k(a['input_tokens_fresh'])}"
            f" cache_read={_k(a['cache_read'])} ({hit}% hit)"
            f" cache_write={_k(a['cache_creation'])}"
        )
    lines.append("-- tool result tokens (est) --")
    for name, tok in sorted(a["tool_result_tokens"].items(), key=lambda x: -x[1]):
        lines.append(f"  {name:<12} {_k(tok):>8}  ({a['tool_calls'].get(name, 0)} calls)")
    lines.append("-- heaviest results --")
    for est, name, brief in a["top_results"]:
        lines.append(f"  {_k(est):>7}  {name:<10} {brief}")
    if a["rereads"]:
        lines.append("-- re-read files --")
        for p, n in sorted(a["rereads"].items(), key=lambda x: -x[1]):
            lines.append(f"  {n}x  {p}")
    return "\n".join(lines)
