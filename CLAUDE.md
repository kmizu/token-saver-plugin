# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Claude Code のトークン消費を削るプラグイン **token-saver** のリポジトリ。リポジトリ自体が
マーケットプレイス（`.claude-plugin/marketplace.json`）で、プラグイン本体は
`plugins/token-saver/` にある。

## Commands

```bash
pytest tests/ -q                                # 全テスト実行
pytest tests/test_tslib.py -q -k reread         # 単一テスト
claude plugin validate ./plugins/token-saver    # プラグイン検証
claude plugin validate .                        # マーケットプレイス検証
```

依存は Python 標準ライブラリのみ（フックの起動コストを最小にするため。依存追加は不可）。

## Architecture

制御は 2 層に分かれている：

1. **純ロジック層** — `plugins/token-saver/scripts/tslib.py` / `auditlib.py` /
   `codemaplib.py`（コードマップ＝軽量コードグラフ。シンボル抽出・mtime 差分更新・照会）。
   すべて副作用のない関数で、ガード判定は `((action, reason), new_state)` を返す。
   **ルールの追加・変更はここだけを触り、必ず `tests/` にテストを先に書く。**
2. **エントリ層** — `guard.py`(PreToolUse) / `post_tool.py`(PostToolUse) /
   `context_probe.py`(UserPromptSubmit) / `session_start.py`(SessionStart) /
   `guardctl.py`・`audit.py`・`codemap.py`(スキル/Bash から起動される CLI)。
   stdin の JSON を読み、tslib を呼び、フック用 JSON を stdout に出すだけの薄い皮。

登録は `hooks/hooks.json`。スキルは `skills/*/SKILL.md`、エージェントは `agents/*.md`。

## Invariants（壊すと事故るので必読）

- **fail-open**: エントリ層は例外を握りつぶして allow に倒す。ガードのバグでユーザーの
  セッションを止めてはいけない。
- **deny-once**: ソフトガードは `state["denied_once"]` に記録し、同一キーの 2 回目は
  必ず allow。これを壊すと deny の無限ループになる（`guard.py` の save 失敗時の
  ソフトガード放棄も同じ理由。消さないこと）。
- **deny 理由は短く＋次の一手つき**: 理由文はそのままモデルの文脈に入る＝トークンを食う。
- **state の置き場**: `tslib.runtime_base_dir()`。WSL2 では XDG_RUNTIME_DIR が存在しない
  ことがある（実際に踏んだバグ）ので、フォールバックは `tempfile.gettempdir()`。
  /tmp 決め打ちにしないこと——Windows ネイティブには /tmp が無い。
- **スキルは `disable-model-invocation: true`**: 常駐トークンをゼロにするため。外すな。
- SessionStart の `source=clear/compact` で state をリセットする。compaction 後は文脈が
  消えるので、再読ガードを維持すると正当な Read を弾いてしまう。
- **codemap の calls は生のまま保存**し、プロジェクト内フィルタ（ノイズ除去）は照会時に
  `project_edges()` で行う。保存時にフィルタすると mtime 増分更新の際に他ファイルの定義
  変化と食い違う。キャッシュは runtime dir 配下（リポジトリを絶対に汚さない）。

## Testing

TDD 前提。挙動を変える PR は tslib のテスト → 実装 → `pytest -q` GREEN →
`claude plugin validate` の順。フックの結合確認は fake stdin で行う
（例は git log か README の開発節を参照。`echo '{...}' | python3 guard.py`）。
