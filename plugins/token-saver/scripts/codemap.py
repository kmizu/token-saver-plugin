#!/usr/bin/env python3
"""codemap CLI — 全文 Read の代わりにコード構造を照会する（薄い皮）。

使い方:
  python3 codemap.py outline <repo相対パス> [--root DIR]   # ファイルのシンボル一覧
  python3 codemap.py find <名前> [--root DIR]              # 定義位置を検索
  python3 codemap.py callers <関数名> [--root DIR]         # プロジェクト内の呼び出し元
  python3 codemap.py build|stats [--root DIR]              # 索引の構築/統計

どのサブコマンドも実行前に mtime 差分で索引を自動更新するので、build は省略可。
出力は file:line のポインタのみ。中身が要る時はその行の近傍だけ Read すること。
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
    ap.add_argument("cmd", choices=["build", "stats", "outline", "find", "callers"])
    ap.add_argument("arg", nargs="?", help="outline: file path / find, callers: symbol name")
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
    if not args.arg:
        ap.error(f"'{args.cmd}' needs an argument")

    if args.cmd == "outline":
        print(cm.render_outline(cmap, _rel(args.arg, root)))
    elif args.cmd == "find":
        rows = cm.find_symbol(cmap, args.arg)
        print("\n".join(f"{r}:{ln} {kind} {name}" for r, ln, kind, name in rows)
              or f"no symbol matching '{args.arg}'")
    elif args.cmd == "callers":
        rows = cm.find_callers(cmap, args.arg)
        print("\n".join(f"{r}:{ln}" for r, ln in rows)
              or f"no project-internal callers of '{args.arg}' (cross-file edges: Python only)")


if __name__ == "__main__":
    main()
