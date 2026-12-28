#!/usr/bin/env python3
"""Replay one scripted coding session through the real Claude Code, with and without the plugin.

A local server stands in for the model, so a run spends no tokens. Claude Code does everything
else for real: it runs the tools, compacts, starts subagents and builds every request. The server
prices those requests, treating what a request shares with an earlier one as a cache read.

The script fixes what the "model" does. The result therefore shows what the plugin takes out of
the requests. It says nothing about how the plugin changes a real model's choices or its quality.

  python3 bench/replay.py [--steps 300] [--without compact,explore]
"""
import argparse, concurrent.futures, gzip, http.server, json, os, pathlib, shutil, subprocess, sysconfig, tempfile, threading

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODEL = "claude-opus-5-6"
# USD per million tokens: cache read, one-hour cache write, output (list prices, December 2026).
PRICES = {"opus": (0.20, 8.0, 20.0), "sonnet": (0.10, 4.0, 10.0)}
CHARS_PER_TOKEN = 4
OUTPUT_TOKENS = 400  # per step, thinking included
SUMMARY = "Summary of the work so far. " * 700  # about 5,000 tokens
EXPLORE_STEPS = 12


def tool(name, **arguments):
    return {"type": "tool_use", "name": name, "input": arguments}


def corpus():
    """About 8 KB of real source per read, never the same slice twice."""
    files = sorted(p for p in pathlib.Path(sysconfig.get_paths()["stdlib"]).glob("*.py") if p.stat().st_size > 30_000)
    for path in files:
        for first in range(1, len(path.read_text(errors="ignore").splitlines()) - 200, 200):
            yield tool("Bash", command=f"sed -n '{first},{first + 199}p' {path}", description="Read code")


def plain(content):
    """Content without its cache markers, in one shape: the markers move with every request."""
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    return [{k: v for k, v in block.items() if k != "cache_control"} for block in blocks]


def shared_prefix(a, b):
    low, high = 0, min(len(a), len(b))
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if a[:middle] == b[:middle] else (low, middle - 1)
    return low


def main_step(index, reads):
    if index % 40 == 20:
        return tool("Agent", description="Find usages", prompt="Find the callers.", subagent_type="Explore", run_in_background=False)
    if index % 10 == 5:
        return tool("Bash", command="for i in $(seq 120); do echo \"test module::case_$i ... ok\"; done; echo 'test result: ok. 120 passed'", description="Run tests")
    return next(reads)


class Model:
    def __init__(self, steps):
        self.steps, self.done, self.reads = steps, 0, corpus()
        self.sent, self.rows, self.lock = {}, [], threading.Lock()

    def answer(self, request):
        """The reply's content block and its usage."""
        names = {t["name"] for t in request.get("tools", [])}
        messages = [{"role": m["role"], "content": plain(m["content"])} for m in request["messages"]]
        text = json.dumps([request.get("tools"), plain(request.get("system", [])), messages], ensure_ascii=False)
        ending = messages[-1]["content"][-1].get("text", "")
        is_main = "Agent" in names
        with self.lock:
            if "<summary>" in ending:
                kind, block, output = "compaction", {"type": "text", "text": f"<summary>{SUMMARY}</summary>"}, len(SUMMARY) // CHARS_PER_TOKEN
            elif is_main:
                kind, output = "main", OUTPUT_TOKENS
                block = main_step(self.done, self.reads) if self.done < self.steps else {"type": "text", "text": "done"}
                self.done += 1
            else:
                kind, output = "explore", OUTPUT_TOKENS
                turns = sum(m["role"] == "assistant" for m in request["messages"])
                block = next(self.reads) if turns < EXPLORE_STEPS else {"type": "text", "text": "Found them. " * 60}
            # The last requests of each loop stand for the cache: a subagent must not push the main one out.
            cached = [old for (name, _), olds in self.sent.items() if name == request["model"] for old in olds]
            shared = max((shared_prefix(text, old) for old in cached), default=0)
            loop = self.sent.setdefault((request["model"], kind), [])
            loop[:] = [*loop, text][-3:]
            row = {"kind": kind, "model": request["model"], "read": shared // CHARS_PER_TOKEN,
                   "write": (len(text) - shared) // CHARS_PER_TOKEN, "output": output}
            self.rows.append(row)
            if block["type"] == "tool_use":
                block = {**block, "id": f"toolu_{len(self.rows):05d}"}
            return block, row


def events(request, block, usage):
    counts = {"input_tokens": 0, "cache_read_input_tokens": usage["read"], "cache_creation_input_tokens": usage["write"]}
    yield "message_start", {"message": {"id": f"msg_{usage['read']}_{usage['write']}", "type": "message", "role": "assistant", "model": request["model"],
                                        "content": [], "stop_reason": None, "stop_sequence": None, "usage": {**counts, "output_tokens": 1}}}
    if block["type"] == "text":
        yield "content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}
        yield "content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": block["text"]}}
    else:
        yield "content_block_start", {"index": 0, "content_block": {**block, "input": {}}}
        yield "content_block_delta", {"index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}}
    yield "content_block_stop", {"index": 0}
    yield "message_delta", {"delta": {"stop_reason": "end_turn" if block["type"] == "text" else "tool_use", "stop_sequence": None},
                            "usage": {"output_tokens": usage["output"]}}
    yield "message_stop", {}


def handler(model):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def reply(self, body, kind="application/json", status=200):
            self.send_response(status)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply(b"{}", status=404)

        do_HEAD = do_GET

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length", 0)))
            if self.headers.get("content-encoding") == "gzip":
                body = gzip.decompress(body)
            if "/messages" not in self.path or "count_tokens" in self.path:
                return self.reply(json.dumps({"input_tokens": len(body) // CHARS_PER_TOKEN}).encode())
            request = json.loads(body)
            stream = (f"event: {t}\ndata: {json.dumps({'type': t, **d})}\n\n" for t, d in events(request, *model.answer(request)))
            self.reply("".join(stream).encode(), "text/event-stream")

    return Handler


def plugin_copy(target):
    """The plugin, allowed to pick a model although the API here is a local stand-in."""
    shutil.copytree(ROOT / "plugins/token-saver", target)
    module = target / "hooks/register.js"
    source = module.read_text()
    assert "return !baseUrl ||" in source
    module.write_text(source.replace("return !baseUrl ||", "return true ||"))
    return target


def run(steps, with_plugin, disabled=""):
    model = Model(steps)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler(model))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as scratch:
        scratch = pathlib.Path(scratch)
        project = scratch / "project"
        project.mkdir()
        # A clean environment: no real credentials, no settings of yours, one local address.
        env = {"PATH": os.environ["PATH"], "HOME": str(scratch), "CLAUDE_CONFIG_DIR": str(scratch / "config"), "IS_SANDBOX": "1",
               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}", "ANTHROPIC_API_KEY": "local-stand-in",
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "TOKEN_SAVER_DISABLE": disabled}
        # 400k is Claude Code's own default for this model; behind a custom address it has to be named.
        command = ["claude", "-p", "Work through the task.", "--model", f"{MODEL}[1m]", "--autocompact", "400k",
                   "--permission-mode", "bypassPermissions", "--output-format", "json"]
        if with_plugin:
            command += ["--plugin-dir", str(plugin_copy(scratch / "plugin"))]
        done = subprocess.run(command, cwd=project, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1800)
    server.shutdown()
    if done.returncode or model.done <= steps:
        raise SystemExit(f"stopped after {model.done} of {steps} steps\n{done.stdout[-2000:]}\n{done.stderr[-2000:]}")
    return model.rows


def cost(row):
    read, write, output = PRICES["sonnet" if "sonnet" in row["model"] else "opus"]
    return (row["read"] * read + row["write"] * write + row["output"] * output) / 1e6


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--steps", type=int, default=300)
    options.add_argument("--without", default="", help="plugin parts to turn off, as in TOKEN_SAVER_DISABLE")
    chosen = options.parse_args()
    with concurrent.futures.ThreadPoolExecutor() as pool:
        runs = {"plain": pool.submit(run, chosen.steps, False), "plugin": pool.submit(run, chosen.steps, True, chosen.without)}
        arms = {name: future.result() for name, future in runs.items()}
    print(f"{'':12}{'requests':>10}{'compactions':>13}{'read':>12}{'written':>11}{'output':>10}{'USD':>9}")
    for name, rows in arms.items():
        total = {key: sum(r[key] for r in rows) for key in ("read", "write", "output")}
        print(f"{name:12}{len(rows):>10}{sum(r['kind'] == 'compaction' for r in rows):>13}{total['read']:>12,}{total['write']:>11,}"
              f"{total['output']:>10,}{sum(map(cost, rows)):>9.2f}")
    for kind in ("main", "explore", "compaction"):
        print(f"  {kind:12}" + "  ".join(f"{name} ${sum(cost(r) for r in rows if r['kind'] == kind):.2f}" for name, rows in arms.items()))
    plain, plugin = (sum(map(cost, rows)) for rows in arms.values())
    print(f"change: {plugin / plain - 1:+.1%}")


if __name__ == "__main__":
    main()
