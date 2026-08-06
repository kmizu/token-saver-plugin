"""Tests for codemaplib (code map = lightweight code graph).

Follows the reference article's design: symbols = nodes, project-internal calls = edges.
Noise removal (excluding builtin and external-library calls) is the key to accuracy.
build is an incremental update by mtime diff. query returns file:line pointers
that substitute for full-file Reads.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "token-saver" / "scripts"))

import codemaplib as cm


PY_SRC = """\
import os

def helper(a, b=1):
    return a + b

class Greeter:
    def greet(self, name):
        print(helper(1, 2))
        return os.path.join("hi", name)

async def fetch_all():
    return helper(3)
"""

TS_SRC = """\
export function loadUser(id: string) {}
const saveUser = async (u: User) => {
  return api.post(u)
}
export class UserStore {}
interface User {}
"""

RS_SRC = """\
pub fn parse_all(input: &str) -> Vec<Node> {}
struct Node {}
pub trait Visitor {}
impl Node {
    fn walk(&self) {}
}
"""

GO_SRC = """\
package main

func Load(id string) error { return nil }

func (s *Store) Save() {}

type Store struct{}
"""


# ---------------------------------------------------------------- Python extraction

def test_extract_python_symbols():
    syms, _ = cm.extract_python(PY_SRC)
    by_name = {s[cm.NAME]: s for s in syms}
    assert by_name["helper"][cm.KIND] == "def"
    assert by_name["helper"][cm.LINE] == 3
    assert by_name["helper"][cm.SIG] == "(a, b)"
    assert by_name["Greeter"][cm.KIND] == "class"
    assert by_name["greet"][cm.KIND] == "method"
    assert by_name["greet"][cm.PARENT] == "Greeter"
    assert by_name["fetch_all"][cm.KIND] == "def"


def test_extract_python_calls_with_builtin_noise_removed():
    _, calls = cm.extract_python(PY_SRC)
    names = [c[0] for c in calls]
    assert names.count("helper") == 2
    assert "print" not in names          # builtins are removed at store time
    assert "join" in names               # external calls are filtered at query time


def test_extract_python_syntax_error_falls_back_to_regex():
    syms, calls = cm.extract_python("def broken(:\n    pass\n\ndef ok(x):\n    pass\n")
    assert any(s[cm.NAME] == "ok" for s in syms)
    assert calls == []


# ---------------------------------------------------------------- other languages (regex)

def test_extract_generic_ts():
    kinds = {s[cm.NAME]: s[cm.KIND] for s in cm.extract_generic(TS_SRC, "ts")[0]}
    assert kinds["loadUser"] == "function"
    assert kinds["saveUser"] == "function"   # arrow const
    assert kinds["UserStore"] == "class"
    assert kinds["User"] == "interface"


def test_extract_generic_rust():
    syms, _ = cm.extract_generic(RS_SRC, "rust")
    pairs = {(s[cm.KIND], s[cm.NAME]) for s in syms}
    assert ("fn", "parse_all") in pairs
    assert ("struct", "Node") in pairs
    assert ("trait", "Visitor") in pairs
    assert ("fn", "walk") in pairs


def test_extract_generic_go():
    syms, _ = cm.extract_generic(GO_SRC, "go")
    pairs = {(s[cm.KIND], s[cm.NAME]) for s in syms}
    assert ("func", "Load") in pairs
    assert ("func", "Save") in pairs         # method with a receiver
    assert ("type", "Store") in pairs


def test_extract_generic_records_calls_raw():
    _, calls = cm.extract_generic(TS_SRC, "ts")
    names = [c[0] for c in calls]
    assert "post" in names       # api.post(u) — stored raw; project filtering happens at query time
    assert "if" not in names
    assert "async" not in names  # syntax keywords never become edges


def test_extract_generic_skips_comment_lines():
    _, calls = cm.extract_generic("// loadUser()\n/* helper() */\n", "ts")
    assert calls == []


def test_generic_cross_file_callers(tmp_path):
    (tmp_path / "a.ts").write_text("export function loadUser(id) {}\n")
    (tmp_path / "b.ts").write_text("const r = loadUser('1')\n")
    m = cm.build_map(str(tmp_path))
    assert ("b.ts", 1) in cm.find_callers(m, "loadUser")


def test_load_map_rejects_stale_version(tmp_path):
    p = tmp_path / "c.json"
    p.write_text('{"version": 1, "files": {}}')
    assert cm.load_map(str(p)) is None


# ---------------------------------------------------------------- symbol body (show)

def test_symbol_body_python_exact_span(tmp_path):
    make_project(tmp_path)
    m = cm.build_map(str(tmp_path))
    out = cm.symbol_body(m, str(tmp_path), "helper")
    assert "src/app.py:3" in out
    assert "def helper" in out
    assert "return a + b" in out
    assert "class Greeter" not in out           # the span ends before the next symbol


def test_symbol_body_generic_spans_to_next_symbol(tmp_path):
    (tmp_path / "u.ts").write_text(
        "export function loadUser(id) {\n  return api.get(id)\n}\n"
        "export function saveUser(u) {\n  return api.post(u)\n}\n")
    m = cm.build_map(str(tmp_path))
    out = cm.symbol_body(m, str(tmp_path), "loadUser")
    assert "loadUser" in out
    assert "api.get" in out
    assert "saveUser" not in out


def test_symbol_doc_signature_and_docstring(tmp_path):
    (tmp_path / "m.py").write_text(
        'def build_thing(a, b=2):\n'
        '    """Build the thing.\n\n    Slowly, with care."""\n'
        '    return a + b\n')
    m = cm.build_map(str(tmp_path))
    out = cm.symbol_doc(m, str(tmp_path), "build_thing")
    assert out.startswith("m.py:1-")
    assert "def build_thing(a, b=2):" in out
    assert "Build the thing." in out
    assert "return a + b" not in out             # the body stays out — that's `show`


def test_symbol_doc_without_docstring_points_to_show(tmp_path):
    make_project(tmp_path)
    m = cm.build_map(str(tmp_path))
    out = cm.symbol_doc(m, str(tmp_path), "helper")
    assert "def helper" in out
    assert "show helper" in out                  # fallback hint to fetch the body


def test_cli_doc(tmp_path, monkeypatch, capsys):
    (tmp_path / "m.py").write_text('def d(x):\n    """Doc line."""\n    return x\n')
    rt = tmp_path / "rt"
    rt.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt))
    out = run_cli(["doc", "d", "--root", str(tmp_path)], monkeypatch, capsys)
    assert "Doc line." in out and "return x" not in out


def test_symbol_body_unknown_name(tmp_path):
    m = cm.build_map(str(tmp_path))
    assert "no symbol" in cm.symbol_body(m, str(tmp_path), "nope")


def test_symbol_body_lines_are_raw_source(tmp_path):
    make_project(tmp_path)
    m = cm.build_map(str(tmp_path))
    out = cm.symbol_body(m, str(tmp_path), "helper")
    lines = out.split("\n")
    assert lines[0].startswith("src/app.py:3-")   # the header carries the range …
    assert "def helper(a, b=1):" in lines         # … so body lines stay raw, unnumbered


def test_cli_show(tmp_path, monkeypatch, capsys):
    make_project(tmp_path)
    rt = tmp_path / "rt"
    rt.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt))
    out = run_cli(["show", "helper", "--root", str(tmp_path)], monkeypatch, capsys)
    assert "def helper" in out


# ---------------------------------------------------------------- build_map

def make_project(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text(PY_SRC)
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "lib.js").write_text("function x() {}")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "hook.py").write_text("def h(): pass")
    (tmp_path / "util.ts").write_text(TS_SRC)
    (tmp_path / "notes.txt").write_text("not code")
    return tmp_path


def test_build_map_walks_and_excludes(tmp_path):
    make_project(tmp_path)
    m = cm.build_map(str(tmp_path))
    assert set(m["files"]) == {"src/app.py", "util.ts"}


def test_build_map_skips_huge_file(tmp_path):
    (tmp_path / "big.py").write_text("x = 1\n" * 200_000)  # > MAX_FILE_SIZE
    m = cm.build_map(str(tmp_path))
    assert "big.py" not in m["files"]


def test_build_map_incremental_reuses_unchanged(tmp_path):
    make_project(tmp_path)
    m1 = cm.build_map(str(tmp_path))
    reads = {"n": 0}

    def counting_read(p):
        reads["n"] += 1
        return Path(p).read_text()

    m2 = cm.build_map(str(tmp_path), old=m1, read_fn=counting_read)
    assert reads["n"] == 0
    assert m2["files"] == m1["files"]

    app = tmp_path / "src" / "app.py"
    app.write_text(PY_SRC + "\ndef extra():\n    pass\n")
    st = app.stat()
    os.utime(app, (st.st_atime + 10, st.st_mtime + 10))
    m3 = cm.build_map(str(tmp_path), old=m2, read_fn=counting_read)
    assert reads["n"] == 1
    assert any(s[cm.NAME] == "extra" for s in m3["files"]["src/app.py"]["symbols"])


def test_build_map_drops_deleted(tmp_path):
    make_project(tmp_path)
    m1 = cm.build_map(str(tmp_path))
    (tmp_path / "util.ts").unlink()
    m2 = cm.build_map(str(tmp_path), old=m1)
    assert "util.ts" not in m2["files"]


# ---------------------------------------------------------------- edges (noise removal)

def test_project_edges_keep_only_defined_names(tmp_path):
    (tmp_path / "a.py").write_text("def helper():\n    return 1\n")
    (tmp_path / "b.py").write_text(
        "import requests\nfrom a import helper\n\ndef run():\n"
        "    helper()\n    requests.get('x')\n"
    )
    m = cm.build_map(str(tmp_path))
    edges = cm.project_edges(m)
    callees = {e[2] for e in edges}
    assert "helper" in callees
    assert "get" not in callees      # external-library calls are removed (the article's noise removal)


# ---------------------------------------------------------------- query / render

def test_render_outline(tmp_path):
    make_project(tmp_path)
    m = cm.build_map(str(tmp_path))
    out = cm.render_outline(m, "src/app.py")
    assert "3" in out and "helper(a, b)" in out
    assert "class Greeter" in out
    assert "greet" in out


def test_render_outline_unknown_file(tmp_path):
    m = cm.build_map(str(tmp_path))
    assert "not indexed" in cm.render_outline(m, "nope.py")


def test_render_outline_drops_kind_when_signature_present(tmp_path):
    make_project(tmp_path)
    m = cm.build_map(str(tmp_path))
    out = cm.render_outline(m, "src/app.py")
    assert "def helper" not in out       # the signature already names it
    assert "helper(a, b)" in out
    assert "class Greeter" in out        # signature-less kinds keep their label


# ---------------------------------------------------------------- overview

def test_render_overview_lists_files_with_top_symbols(tmp_path):
    make_project(tmp_path)
    m = cm.build_map(str(tmp_path))
    out = cm.render_overview(m)
    assert "src/" in out and "util.ts" in out    # shared directories become group headers
    app_line = next(l for l in out.splitlines() if "app.py" in l)
    assert "helper" in app_line and "Greeter" in app_line and "fetch_all" in app_line
    # methods stay below overview granularity
    assert "greet" not in app_line.replace("Greeter", "")


def test_render_overview_lists_public_symbols_first(tmp_path):
    (tmp_path / "m.py").write_text(
        "def _hidden(): pass\n" + "\n".join(f"def pub{i}(): pass" for i in range(8)))
    m = cm.build_map(str(tmp_path))
    out = cm.render_overview(m, per_file=8)
    assert "pub7" in out                         # all public names fit …
    assert "_hidden" not in out                  # … because privates yield their slot


def test_render_overview_caps_symbols_per_file(tmp_path):
    (tmp_path / "big.py").write_text("\n".join(f"def f{i}(): pass" for i in range(20)))
    m = cm.build_map(str(tmp_path))
    out = cm.render_overview(m, per_file=8)
    assert "f0" in out and "f7" in out
    assert "f19" not in out
    assert "+12" in out                  # count of what was elided
    assert "outline" in out              # tells the model how to dig deeper


def test_cli_overview(tmp_path, monkeypatch, capsys):
    make_project(tmp_path)
    rt = tmp_path / "rt"
    rt.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt))
    out = run_cli(["overview", "--root", str(tmp_path)], monkeypatch, capsys)
    assert "app.py" in out and "helper" in out


def test_find_symbol_exact_then_substring(tmp_path):
    make_project(tmp_path)
    m = cm.build_map(str(tmp_path))
    rows = cm.find_symbol(m, "helper")
    assert rows == [("src/app.py", 3, "def", "helper")]
    rows = cm.find_symbol(m, "load")          # substring match
    assert ("util.ts", 1, "function", "loadUser") in rows


def test_find_callers(tmp_path):
    make_project(tmp_path)
    m = cm.build_map(str(tmp_path))
    rows = cm.find_callers(m, "helper")
    assert ("src/app.py", 8) in rows
    assert ("src/app.py", 12) in rows
    assert cm.find_callers(m, "no_such_fn") == []


def test_map_stats(tmp_path):
    make_project(tmp_path)
    m = cm.build_map(str(tmp_path))
    s = cm.map_stats(m)
    assert s["files"] == 2
    assert s["symbols"] >= 6
    assert s["edges"] >= 2


# ---------------------------------------------------------------- cache

def test_cache_path_stable_and_distinct():
    p1 = cm.cache_path("/a/b", base_dir="/x")
    p2 = cm.cache_path("/a/c", base_dir="/x")
    assert p1 != p2
    assert p1.startswith("/x/codemap/")
    assert p1 == cm.cache_path("/a/b", base_dir="/x")


# ---------------------------------------------------------------- CLI (thin shell)

def run_cli(argv, monkeypatch, capsys):
    import codemap
    monkeypatch.setattr(sys, "argv", ["codemap.py"] + argv)
    codemap.main()
    return capsys.readouterr().out


def test_cli_find_end_to_end(tmp_path, monkeypatch, capsys):
    make_project(tmp_path)
    rt = tmp_path / "rt"
    rt.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt))
    out = run_cli(["find", "helper", "--root", str(tmp_path)], monkeypatch, capsys)
    assert "src/app.py:3" in out


def test_cli_outline_and_stats_use_cache(tmp_path, monkeypatch, capsys):
    make_project(tmp_path)
    rt = tmp_path / "rt"
    rt.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt))
    out = run_cli(["outline", "src/app.py", "--root", str(tmp_path)], monkeypatch, capsys)
    assert "class Greeter" in out
    out = run_cli(["stats", "--root", str(tmp_path)], monkeypatch, capsys)
    assert "files" in out
    cache_files = list((rt / "claude-token-saver" / "codemap").glob("*.json"))
    assert len(cache_files) == 1


def test_cli_callers(tmp_path, monkeypatch, capsys):
    make_project(tmp_path)
    rt = tmp_path / "rt"
    rt.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt))
    out = run_cli(["callers", "helper", "--root", str(tmp_path)], monkeypatch, capsys)
    assert "src/app.py:8" in out
