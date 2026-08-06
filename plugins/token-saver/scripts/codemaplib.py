"""Pure logic for the code map (a lightweight code graph).

Reference: zenn.dev/nocodesolutions/articles/19f0d415af42be
Letting exploration go through "queries against the structure" instead of
"reading whole files" cuts tokens to roughly 1/10. To that end:
- Nodes = symbols (class / def / method / struct ...), indexed with file:line.
- Edges = calls. As the article's experiments showed, **noise removal is the key
  to accuracy**, so builtins are excluded at extraction time and out-of-project
  calls at query time (project_edges).
- The index updates incrementally by mtime diff. The cache lives in the runtime
  dir and never dirties the repository.

Python is extracted precisely via ast; other languages lightly via per-line
regexes (stdlib only).
"""
from __future__ import annotations

import ast
import builtins
import hashlib
import json
import os
import re

from tslib import runtime_base_dir

# symbol = [KIND, NAME, LINE, PARENT, SIG, END]  (END: last line, None when unknown)
KIND, NAME, LINE, PARENT, SIG, END = 0, 1, 2, 3, 4, 5

MAP_VERSION = 3  # v3: symbols carry an end line for `show`; older caches are discarded

MAX_FILE_SIZE = 1_000_000   # bytes: anything larger is treated as generated and not indexed
MAX_FILES = 5_000           # runaway protection for huge monorepos

PY_BUILTINS = frozenset(dir(builtins))

EXCLUDED_DIRS = frozenset({
    "node_modules", "vendor", "venv", "dist", "build", "target",
    "__pycache__", "coverage", "out",
})

LANG_BY_EXT = {
    ".py": "python",
    ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js",
    ".ts": "ts", ".tsx": "ts",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".scala": "scala", ".sc": "scala",
    ".kt": "kotlin",
    ".rb": "ruby",
}

_JS_PATTERNS = [
    ("function", r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(\w+)"),
    ("function", r"^\s*(?:export\s+)?(?:const|let|var)\s+(\w+)\s*=.*=>"),
    ("class", r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(\w+)"),
]
GENERIC_PATTERNS = {
    "python": [
        ("def", r"^\s*(?:async\s+)?def\s+(\w+)"),
        ("class", r"^\s*class\s+(\w+)"),
    ],
    "js": _JS_PATTERNS,
    "ts": _JS_PATTERNS + [
        ("interface", r"^\s*(?:export\s+)?interface\s+(\w+)"),
        ("type", r"^\s*(?:export\s+)?type\s+(\w+)\s*="),
    ],
    "rust": [
        ("fn", r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+(\w+)"),
        ("struct", r"^\s*(?:pub(?:\([^)]*\))?\s+)?struct\s+(\w+)"),
        ("enum", r"^\s*(?:pub(?:\([^)]*\))?\s+)?enum\s+(\w+)"),
        ("trait", r"^\s*(?:pub(?:\([^)]*\))?\s+)?trait\s+(\w+)"),
        ("impl", r"^\s*impl(?:<[^>]*>)?\s+(\w+)"),
    ],
    "go": [
        ("func", r"^\s*func\s+(?:\([^)]*\)\s*)?(\w+)\s*\("),
        ("type", r"^\s*type\s+(\w+)\s+"),
    ],
    "java": [
        ("class", r"^\s*(?:public\s+|private\s+|protected\s+|static\s+|final\s+|abstract\s+)*"
                  r"(?:class|interface|enum|record)\s+(\w+)"),
    ],
    "scala": [
        ("def", r"^\s*(?:override\s+|private\S*\s+|protected\S*\s+|final\s+)*def\s+(\w+)"),
        ("class", r"^\s*(?:sealed\s+|abstract\s+|final\s+|case\s+)*(?:class|object|trait)\s+(\w+)"),
    ],
    "kotlin": [
        ("fun", r"^\s*(?:override\s+|private\s+|protected\s+|suspend\s+|inline\s+)*fun\s+(?:<[^>]*>\s*)?(\w+)"),
        ("class", r"^\s*(?:data\s+|sealed\s+|abstract\s+|open\s+)*(?:class|object|interface)\s+(\w+)"),
    ],
    "ruby": [
        ("def", r"^\s*def\s+(?:self\.)?(\w+)"),
        ("class", r"^\s*(?:class|module)\s+(\w+)"),
    ],
}
_COMPILED = {
    lang: [(kind, re.compile(rx)) for kind, rx in pats]
    for lang, pats in GENERIC_PATTERNS.items()
}

# name-before-paren scan for generic call extraction
CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
COMMENT_LINE_RE = re.compile(r"^\s*(//|#|\*|/\*|--|;)")
# Syntax keywords across the supported languages that would otherwise look like calls.
GENERIC_CALL_STOPWORDS = frozenset(
    "if for while switch catch return new function func fn def class do else elif match "
    "when case try raise throw assert yield await async defer select loop impl where let "
    "var const type struct enum trait interface print println panic sizeof typeof super "
    "require import include use".split()
)


# ---------------------------------------------------------------- extraction

def extract_python(source: str):
    """Extract symbols and calls via ast. Broken sources fall back to regex."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return extract_generic(source, "python")

    symbols: list = []
    calls: list = []

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.cls = None

        def visit_ClassDef(self, node):
            symbols.append(["class", node.name, node.lineno, self.cls, "",
                            getattr(node, "end_lineno", None)])
            prev, self.cls = self.cls, node.name
            self.generic_visit(node)
            self.cls = prev

        def _fn(self, node):
            kind = "method" if self.cls else "def"
            args = [a.arg for a in node.args.args if a.arg not in ("self", "cls")]
            symbols.append([kind, node.name, node.lineno, self.cls, f"({', '.join(args)})",
                            getattr(node, "end_lineno", None)])
            self.generic_visit(node)

        visit_FunctionDef = _fn
        visit_AsyncFunctionDef = _fn

        def visit_Call(self, node):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else getattr(f, "attr", None)
            if name and name not in PY_BUILTINS:
                calls.append([name, node.lineno])
            self.generic_visit(node)

    Visitor().visit(tree)
    return symbols, calls


def extract_generic(source: str, lang: str):
    """Symbols via per-line regexes; calls via a name-before-paren scan.

    Calls are stored raw (minus syntax keywords and the line's own definition);
    project filtering happens at query time in project_edges, same as Python.
    """
    symbols: list = []
    calls: list = []
    for lineno, line in enumerate(source.splitlines(), 1):
        if COMMENT_LINE_RE.match(line):
            continue
        defined = None
        for kind, rx in _COMPILED.get(lang, ()):
            m = rx.match(line)
            if m:
                symbols.append([kind, m.group(1), lineno, None, "", None])
                defined = m.group(1)
                break
        for m in CALL_RE.finditer(line):
            name = m.group(1)
            if name != defined and name not in GENERIC_CALL_STOPWORDS:
                calls.append([name, lineno])
    return symbols, calls


# ---------------------------------------------------------------- build

def _read_text(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def _walk(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in EXCLUDED_DIRS and not d.startswith(".")
        )
        for fn in sorted(filenames):
            if fn.endswith((".min.js", ".min.css")):
                continue
            if os.path.splitext(fn)[1] in LANG_BY_EXT:
                yield os.path.relpath(os.path.join(dirpath, fn), root)


def build_map(root: str, old: dict | None = None, read_fn=None) -> dict:
    """Build the index. When old is given, files whose mtime matches are not re-parsed."""
    root = os.path.abspath(root)
    read = read_fn or _read_text
    old_files = (old or {}).get("files", {})
    files: dict = {}
    truncated = False

    for rel in _walk(root):
        if len(files) >= MAX_FILES:
            truncated = True
            break
        path = os.path.join(root, rel)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_size > MAX_FILE_SIZE:
            continue
        prev = old_files.get(rel)
        if prev and prev.get("mtime") == st.st_mtime:
            files[rel] = prev
            continue
        try:
            source = read(path)
        except OSError:
            continue
        lang = LANG_BY_EXT[os.path.splitext(rel)[1]]
        if lang == "python":
            symbols, calls = extract_python(source)
        else:
            symbols, calls = extract_generic(source, lang)
        files[rel] = {"mtime": st.st_mtime, "symbols": symbols, "calls": calls}

    return {"version": MAP_VERSION, "root": root, "files": files, "truncated": truncated}


# ---------------------------------------------------------------- query

def project_edges(cmap: dict):
    """Return only calls to names defined inside the project as edges (noise removal)."""
    defined = {s[NAME] for f in cmap["files"].values() for s in f["symbols"]}
    edges = []
    for rel in sorted(cmap["files"]):
        for name, line in cmap["files"][rel].get("calls", []):
            if name in defined:
                edges.append((rel, line, name))
    return edges


def render_outline(cmap: dict, rel: str) -> str:
    f = cmap["files"].get(rel)
    if not f:
        return f"{rel}: not indexed (path must be repo-relative; see `stats` for scope)"
    out = [f"{rel} — {len(f['symbols'])} symbols"]
    for kind, name, line, parent, sig, *_ in f["symbols"]:
        indent = "  " if parent else ""
        # A signature already names the symbol; the kind label adds nothing then.
        label = f"{name}{sig}" if sig else f"{kind} {name}"
        out.append(f"{line} {indent}{label}")
    return "\n".join(out)


def render_overview(cmap: dict, per_file: int = 6) -> str:
    """One line per file: top-level symbol names, capped, public first, grouped
    under shared directory headers. The whole-repo entry point — outline/doc/show
    are the drill-downs, so names alone are enough here."""
    files = cmap["files"]
    out = [f"{len(files)} files — drill down: `outline <dir/file>` `doc|show <symbol>`"]
    last_dir = None
    for rel in sorted(files):
        syms = [s for s in files[rel]["symbols"] if not s[PARENT]]
        if not syms:
            continue
        d, base = os.path.split(rel)
        if d != last_dir:
            if d:
                out.append(d + "/")
            last_dir = d
        ordered = sorted(syms, key=lambda s: s[NAME].startswith("_"))  # public first
        names = " ".join(s[NAME] for s in ordered[:per_file])
        extra = f" (+{len(syms) - per_file} more)" if len(syms) > per_file else ""
        indent = "  " if d else ""
        out.append(f"{indent}{base} ({len(files[rel]['symbols'])}): {names}{extra}")
    return "\n".join(out)


def find_symbol(cmap: dict, query: str, limit: int = 50):
    """Prefer exact matches; otherwise substring matches (case-insensitive)."""
    q = query.lower()
    exact, sub = [], []
    for rel in sorted(cmap["files"]):
        for s in cmap["files"][rel]["symbols"]:
            row = (rel, s[LINE], s[KIND], s[NAME])
            if s[NAME] == query:
                exact.append(row)
            elif q in s[NAME].lower():
                sub.append(row)
    return (exact if exact else sub)[:limit]


def find_callers(cmap: dict, name: str, limit: int = 50):
    return [(rel, line) for rel, line, callee in project_edges(cmap) if callee == name][:limit]


def symbol_body(cmap: dict, root: str, name: str) -> str:
    """Just the named symbol's source with a file:line header — a Read replacement.

    Python spans come from ast end_lineno; generic ones run to the next symbol.
    """
    hits = [(rel, s) for rel in sorted(cmap["files"])
            for s in cmap["files"][rel]["symbols"] if s[NAME] == name]
    if not hits:
        return f"no symbol named '{name}' (try `find` for substring matches)"
    rel, sym = hits[0]
    start = sym[LINE]
    end = sym[END] if len(sym) > END else None
    if not end:
        following = [s[LINE] for s in cmap["files"][rel]["symbols"] if s[LINE] > start]
        end = min(following) - 1 if following else start + 40
    try:
        with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return f"{rel}:{start} (file unreadable — Read it instead)"
    end = min(end, len(lines))
    # The header carries the exact range, so body lines stay raw (no number column).
    body = "\n".join(lines[start - 1:end])
    extra = f" (+{len(hits) - 1} more definitions: `find {name}`)" if len(hits) > 1 else ""
    return f"{rel}:{start}-{end}{extra}\n{body}"


def symbol_doc(cmap: dict, root: str, name: str) -> str:
    """Signature + docstring only — the understanding-phase view. `show` is for
    when the body itself is needed (usually right before editing it)."""
    hits = [(rel, s) for rel in sorted(cmap["files"])
            for s in cmap["files"][rel]["symbols"] if s[NAME] == name]
    if not hits:
        return f"no symbol named '{name}' (try `find` for substring matches)"
    rel, sym = hits[0]
    start = sym[LINE]
    end = (sym[END] if len(sym) > END and sym[END] else start)
    try:
        source = _read_text(os.path.join(root, rel))
    except OSError:
        return f"{rel}:{start} (file unreadable — Read it instead)"
    lines = source.splitlines()
    sig_lines: list = []
    for n in range(start, min(start + 5, len(lines) + 1)):
        sig_lines.append(lines[n - 1])
        if lines[n - 1].rstrip().endswith((":", "{")):
            break
    doc = None
    if rel.endswith(".py"):
        try:
            for node in ast.walk(ast.parse(source)):
                if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                        and node.name == name and node.lineno == start):
                    doc = ast.get_docstring(node)
                    break
        except (SyntaxError, ValueError):
            pass
    head = f"{rel}:{start}-{end}\n" + "\n".join(sig_lines)
    if doc:
        return f'{head}\n"""{doc}"""'
    return f"{head}\n(no docstring — `show {name}` for the body)"


def map_stats(cmap: dict) -> dict:
    files = cmap["files"]
    return {
        "files": len(files),
        "symbols": sum(len(f["symbols"]) for f in files.values()),
        "edges": len(project_edges(cmap)),
        "truncated": cmap.get("truncated", False),
    }


# ---------------------------------------------------------------- cache

def cache_path(root: str, base_dir: str | None = None) -> str:
    base = base_dir or runtime_base_dir()
    digest = hashlib.sha1(os.path.abspath(root).encode()).hexdigest()[:12]
    return os.path.join(base, "codemap", f"{digest}.json")


def load_map(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            cmap = json.load(f)
        if cmap.get("version") == MAP_VERSION and isinstance(cmap.get("files"), dict):
            return cmap
    except (OSError, ValueError):
        pass
    return None


def save_map(path: str, cmap: dict) -> bool:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cmap, f)
        os.replace(tmp, path)
        return True
    except OSError:
        return False
