#!/usr/bin/env python3
"""codemap CLI — query code structure instead of full-file Reads (a thin shell).

Usage:
  python3 codemap.py overview [--root DIR]                       # whole-repo map, one line per file
  python3 codemap.py outline <repo-relative path> [--root DIR]   # list a file's symbols
  python3 codemap.py find <name> [--root DIR]                    # locate a definition
  python3 codemap.py doc <name> [--root DIR]                     # signature + docstring only
  python3 codemap.py show <name> [--root DIR]                    # print just that symbol's body
  python3 codemap.py callers <function name> [--root DIR]        # project-internal callers
  python3 codemap.py build|stats [--root DIR]                    # build the index / stats

Every subcommand auto-refreshes the index by mtime diff before running, so build
can be skipped. Output is file:line pointers only. When the content is needed,
Read only the vicinity of that line.
"""
import argparse
import os
import sys

import codemaplib as cm


def _rel(arg: str, root: str) -> str:
    if os.path.isabs(arg):
        return os.path.relpath(arg, root)
    return os.path.normpath(arg)


def main() -> None:
    ap = argparse.ArgumentParser(prog="codemap", add_help=True)
    ap.add_argument("cmd", choices=["build", "stats", "overview", "outline", "find",
                                    "doc", "show", "callers"])
    ap.add_argument("arg", nargs="?", help="outline: file path / find, show, callers: symbol name")
    ap.add_argument("--root", default=os.getcwd())
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    cpath = cm.cache_path(root)
    cmap = cm.build_map(root, old=cm.load_map(cpath))
    cm.save_map(cpath, cmap)

    if args.cmd in ("build", "stats"):
        s = cm.map_stats(cmap)
        extra = " (TRUNCATED: raise MAX_FILES or narrow --root)" if s["truncated"] else ""
        print(f"files={s['files']} symbols={s['symbols']} edges={s['edges']}{extra}")
        return
    if args.cmd == "overview":
        print(cm.render_overview(cmap))
        return
    if not args.arg:
        ap.error(f"'{args.cmd}' needs an argument")

    if args.cmd == "outline":
        print(cm.render_outline(cmap, _rel(args.arg, root)))
    elif args.cmd == "find":
        rows = cm.find_symbol(cmap, args.arg)
        print("\n".join(f"{r}:{ln} {kind} {name}" for r, ln, kind, name in rows)
              or f"no symbol matching '{args.arg}'")
    elif args.cmd == "doc":
        print(cm.symbol_doc(cmap, root, args.arg))
    elif args.cmd == "show":
        print(cm.symbol_body(cmap, root, args.arg))
    elif args.cmd == "callers":
        rows = cm.find_callers(cmap, args.arg)
        print("\n".join(f"{r}:{ln}" for r, ln in rows)
              or f"no project-internal callers of '{args.arg}' found")


if __name__ == "__main__":
    main()
